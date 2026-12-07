"""One-click battery export through the real sale service and controller."""
import asyncio
from datetime import datetime, timezone
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_sale_adapter as fixtures


class ManualFloorAdapterTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AdapterTests.asyncSetUp
    asyncTearDown = fixtures.AdapterTests.asyncTearDown
    service = fixtures.AdapterTests.service
    poll = fixtures.AdapterTests.poll

    async def prepare(self, soc=51, charge_active=False):
        self.charge = SimpleNamespace(active=charge_active)
        self.device_registers[213] = 175
        self.hass.states.async_set('sensor.inverter_battery', soc)
        quarter = int(time.time()) // 900 * 900
        rows = [
            {'time': datetime.fromtimestamp(quarter + offset * 900, timezone.utc).isoformat(),
             'eur_mwh': 240}
            for offset in range(32)
        ]
        self.hass.states.async_set('sensor.jarvis_spot_ote', 5, {
            'fetched_at': datetime.now(timezone.utc).isoformat(), 'rate': 25, 'rows': rows})
        device = self.hass.config_entries.async_entries('solarman')[0].runtime_data.device
        execute = device.execute

        async def sample_grid(code, address, **kwargs):
            result = await execute(code, address, **kwargs)
            if code == 16:
                if address == 142:
                    grid = -500 if self.device_registers[142] == 0 else 20
                    self.hass.states.async_set('sensor.inverter_grid_power', grid)
                self.poll()
            return result

        device.execute = sample_grid
        await self.module.async_setup_sales(self.hass, {}, self.charge)
        self.data = self.hass.data[self.module.KEY]
        self.tick = next(fn for fn in self.ticks if fn.__name__ == 'tick')
        await self.tick()
        self.sale = self.data['battery_controller']
        self.settings = self.data['settings']
        self.assertEqual(self.hass.states.get('sensor.jarvis_energy_sales').attributes['sale_floor_soc'], 100)

    async def test_starts_below_sixty_and_stops_at_forty_without_restart(self):
        await self.prepare(41)
        await self.service('start_sale_to_40', {})
        self.assertEqual(self.sale.record['purpose'], 'manual_40')
        self.assertEqual(self.sale.record['minimum_soc'], 40)
        self.assertEqual([self.device_registers[a] for a in range(166, 172)], [40] * 6)
        await self.tick()
        self.assertTrue(self.sale.active)
        self.assertEqual(self.device_registers[142], 0)
        self.hass.states.async_set('sensor.inverter_battery', 40)
        await self.tick()
        self.assertFalse(self.sale.active)
        self.assertTrue(self.sale.last_stop['stop_verified'])
        self.assertEqual(self.sale.last_stop['reason'], 'reserve')
        self.assertEqual(self.device_registers[142], 2)
        self.assertEqual([self.device_registers[a] for a in range(166, 172)], [30] * 6)
        self.hass.states.async_set('sensor.inverter_battery', 45)
        await self.tick()
        self.assertFalse(self.sale.active)
        self.assertFalse(self.settings['automatic'])

    async def test_pv_handover_and_targeted_stop_keep_automatic_choice(self):
        await self.prepare()
        self.settings.update(pv_verified=True)
        await self.service('start_sale', {'mode': 'pv', 'power_w': 500, 'duration_minutes': 10})
        self.assertTrue(self.data['controller'].active)
        await self.service('stop_sale_to_40', {})
        self.assertTrue(self.data['controller'].active)
        self.settings.update(automatic=True, requested_automatic=True)
        await self.service('start_sale_to_40', {})
        self.assertFalse(self.data['controller'].active)
        self.assertTrue(self.settings['last_sale_stop']['stop_verified'])
        self.assertEqual(self.sale.record['minimum_soc'], 40)
        await self.service('stop_sale_to_40', {})
        self.assertFalse(self.sale.active)
        self.assertTrue(self.settings['automatic'])
        self.assertTrue(self.settings['requested_automatic'])

    async def test_start_rejects_charging_and_at_floor_without_writes(self):
        await self.prepare(charge_active=True)
        with self.assertRaises(ValueError):
            await self.service('start_sale_to_40', {})
        self.charge.active = False
        for soc in (40, 35, 'unavailable'):
            with self.subTest(soc=soc):
                self.hass.states.async_set('sensor.inverter_battery', soc)
                with self.assertRaises(ValueError):
                    await self.service('start_sale_to_40', {})
        self.assertFalse(self.sale.active)
        self.assertEqual(self.raw_writes, [])
        self.assertEqual(self.writes, [])

    async def test_existing_automatic_recovery_survives_rejected_and_completed_manual_sale(self):
        await self.prepare()
        self.settings.update(automatic=True, requested_automatic=True)
        proof = {
            'id': 'earlier-automatic-sale', 'purpose': 'automatic', 'reason': 'health',
            'stop_verified': True, 'conflicts': {}, 'phase': 'complete',
            'failure_context': {'health': {
                'healthy': False, 'transient_only': True,
                'issues': [{'code': 'stale', 'entity_id': 'sensor.inverter_battery'}]}}}
        self.sale.last_stop = proof.copy()
        await self.tick()
        pending = dict(self.settings['measurement_recovery'])
        self.assertTrue(pending['pending'])
        self.assertFalse(self.settings['automatic'])

        # This fails after admission reads the native pack rather than at the UI.
        self.device_registers[213] = 0
        with self.assertRaises(ValueError):
            await self.service('start_sale_to_40', {})
        self.assertEqual(self.settings['measurement_recovery'], pending)
        self.device_registers[213] = 175
        await self.service('start_sale_to_40', {})
        await self.tick()
        await self.service('stop_sale_to_40', {})
        self.assertFalse(self.sale.active)
        self.assertEqual(self.settings['measurement_recovery'], pending)
        self.assertEqual(self.settings['battery_sale_proof'], proof)
        self.assertEqual(self.settings['handled_battery_stop_id'], proof['id'])

        await self.tick()
        future = int(time.time()) + 32
        with patch.object(self.module.time, 'time', return_value=future):
            for state in self.hass.states.async_all():
                state.last_reported = datetime.fromtimestamp(future, timezone.utc)
            await self.tick()
        self.assertTrue(self.settings['automatic'], self.hass.states.get('sensor.jarvis_energy_sales').attributes['reason'])
        self.assertFalse(self.settings['inhibited'])
        self.assertFalse(self.settings['measurement_recovery']['pending'])
        self.assertEqual(self.settings['measurement_recovery']['stop_id'], proof['id'])

    async def test_unconfirmed_pv_cleanup_never_starts_battery(self):
        await self.prepare()
        self.settings.update(pv_verified=True)
        await self.service('start_sale', {'mode': 'pv', 'power_w': 500, 'duration_minutes': 10})
        self.device_reject = True
        with self.assertRaises((ValueError, RuntimeError)):
            await self.service('start_sale_to_40', {})
        self.assertFalse(self.sale.active)
        self.assertTrue(self.data['controller'].active)
        self.assertNotIn((142, [0]), self.raw_writes)

    async def test_manual_override_keeps_current_price_and_health_guards(self):
        await self.prepare()
        alarm = 'binary_sensor.inverter_battery_fault'
        self.hass.states.async_set(alarm, 'on')
        with self.assertRaises(ValueError):
            await self.service('start_sale_to_40', {})
        self.hass.states.async_set(alarm, 'off')
        self.hass.states.async_set('sensor.jarvis_spot_ote', 0, {'rows': [], 'rate': 25})
        with self.assertRaises(ValueError):
            await self.service('start_sale_to_40', {})
        self.assertFalse(self.sale.active)
        self.assertEqual(self.raw_writes, [])
        self.assertEqual(self.writes, [])

    async def test_two_start_calls_create_one_transaction(self):
        await self.prepare()
        results = await asyncio.gather(
            self.service('start_sale_to_40', {}), self.service('start_sale_to_40', {}),
            return_exceptions=True)
        self.assertTrue(any(result is None for result in results))
        self.assertTrue(self.sale.active)
        starts = [row for row in self.data['journal'].recent(100) if row['kind'] == 'battery_native_start']
        self.assertEqual(len(starts), 1)
