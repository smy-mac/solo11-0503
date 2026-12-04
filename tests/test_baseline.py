import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from landfill_ops import audit, cell, coupling, flare, gas, geometry, haul, ledger, liquid, store
from landfill_ops.demo import play, run
from landfill_ops.store import Store


FIXTURE = Path(__file__).resolve().parents[1] / 'landfill_ops' / 'fixtures' / 'handover.json'


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / 'landfill_ops'
        for module in (audit, cell, coupling, flare, gas, geometry, haul, ledger, liquid, store):
            print(module.__file__, flush=True)
            if Path(module.__file__).resolve().parent != root:
                raise AssertionError(module.__file__)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.s = Store(self.path)
        self.s.init()
        self.addCleanup(self.s.db.close)
        self.index = 0
        self.steps = json.loads(FIXTURE.read_text())

    def event(self, op, reason=None, actual=False, **data):
        self.index += 1
        key = f'test-{self.index}'
        payload = {'at': f'2043-01-01T{self.index // 60:02}:{self.index % 60:02}:00Z', 'request': key, **data}
        if actual:
            payload.setdefault('receipt', key)
        reply = self.s.execute(op, payload)
        self.assertEqual(reply['accepted'], reason is None, reply)
        if reason:
            self.assertIn(reason, reply['reasons'])
        return reply

    def balances(self, **expected):
        report = audit.audit(self.s.db)
        self.assertTrue(report['consistent'], report['differences'])
        for key, value in expected.items():
            self.assertEqual(report['liquid_liters'][key], str(value), key)

    def state(self):
        return audit.snapshot(self.s.db)

    def fixture_prefix(self, op, **fields):
        index = next(i for i, step in enumerate(self.steps) if step['op'] == op and all(step['data'].get(k) == v for k,v in fields.items()))
        play(self.s, self.steps[:index])

    def test_handover_and_exact_intermediate_ledgers(self):
        results = play(self.s, self.steps)
        final = run(self.s)
        self.assertEqual(run(self.s), final)
        self.assertEqual(len(audit.audit(self.s.db)['commands']), len(self.steps))
        for op, selector, values in [
            ('liquid.accrue', {'shift': 'covered'}, {'well:WA': '50'}),
            ('liquid.accrue', {'shift': 'damaged'}, {'well:WA': '110'}),
            ('liquid.pump', {'plan': 'lower-A'}, {'well:WA': '60'}),
            ('liquid.return', {'trip': 'first-C'}, {'well:WC': '80', 'pool:PC': '85', 'truck:T': '0', 'facility:R': '15'}),
            ('gas.repair', {'well': 'GA'}, {'well:WG': '65'}),
        ]:
            step = next(step for step in self.steps if step['op'] == op and all(step['data'].get(k) == v for k,v in selector.items()))
            sequence = results[step['data']['request']]['seq']
            report = audit.audit(self.s.db, seq=sequence)
            for key, value in values.items():
                self.assertEqual(report['liquid_liters'][key], value)
            if selector == {'shift': 'damaged'}:
                self.assertEqual(report['faces']['A']['state'], 'restricted')
                self.assertEqual(report['faces']['B']['state'], 'open')
        self.assertEqual(final['gas_windows_sl']['F:W2'], {'extracted': '100', 'burned': '30', 'unburned': '50', 'pending': '20'})
        self.assertEqual(final['faces']['G']['occupied_m3'], '16')
        self.assertEqual(final['faces']['G']['received_kg'], '100')
        self.balances(**{'pool:PC': 100, 'well:WC': 50, 'treated:R': 0})

    def test_atomic_condensate_failure_after_posting(self):
        self.fixture_prefix('gas.repair', well='GA')
        repair = next(step['data'] for step in self.steps if step['op'] == 'gas.repair')
        before = audit.audit(self.s.db)
        state = self.state()
        def fault(point):
            self.assertEqual(point, 'after_condensate')
            raise RuntimeError('中断')
        with Store(self.path, fault=fault) as failing:
            with self.assertRaises(RuntimeError):
                failing.execute('gas.repair', repair)
        with Store(self.path) as reopened:
            self.assertEqual(audit.audit(reopened.db), before)
            self.assertEqual(audit.snapshot(reopened.db), state)
            reply = reopened.execute('gas.repair', repair)
            self.assertTrue(reply['accepted'])
            duplicate = reopened.execute('gas.repair', {**repair, 'request': 'resend'})
            self.assertEqual(reply, duplicate)
            conflict = reopened.execute('gas.repair', {**repair, 'request': 'conflict', 'condensate_liters': 11})
            self.assertEqual(conflict['reasons'], ['identity_conflict'])
        self.balances(**{'well:WG': 65})

    def test_cell_capacity_exact_versions_and_concurrent_resources(self):
        self.fixture_prefix('cell.claim', id='un-A')
        common = dict(face='A', kind='unload', crew='crew', channels=['lane-A'], category='domestic')
        self.event('cell.claim', 'capacity_exceeded', id='large', equipment='E', volume='60.0001', **common)
        self.event('cell.claim', 'wrong_category', id='bad', equipment='E', volume=1, **{**common, 'category': 'other'})
        version = self.state()['face']['A']['_version']
        self.event('cell.claim', 'stale_version', id='stale', equipment='E', volume=1, expected={'face:A':version - 1}, **common)
        before = len(audit.audit(self.s.db)['commands'])
        with self.assertRaises(ValueError):
            self.event('cell.claim', id='invalid', equipment='E', volume=True, **common)
        self.assertEqual(len(audit.audit(self.s.db)['commands']), before)
        barrier = Barrier(2)
        def contend(index):
            with Store(self.path) as conn:
                barrier.wait(timeout=5)
                return conn.execute('cell.claim', {'request': f'contend-{index}', 'id': f'c{index}', 'equipment': f'E{index}',
                                                   'volume': '60.0000', 'at': '2043-01-01T00:20:00Z', **common})
        with ThreadPoolExecutor(max_workers=2) as executor:
            result = list(executor.map(contend, (1,2)))
        self.assertEqual(sum(row['accepted'] for row in result), 1)
        self.assertIn(['resource_conflict'], [row['reasons'] for row in result])
        job = next(row['object'] for row in result if row['accepted'])
        self.index = 20
        self.event('cell.unload', id='real', job=job, face='A', category='domestic', mass=10, volume='59.9999', actual=True)
        self.event('cell.finish', id=job, state='cancelled')
        self.assertEqual(audit.audit(self.s.db)['faces']['A']['occupied_m3'], '599999/10000')
        self.event('cell.claim', id='last', equipment='E', volume='0.0001', **common)
        self.event('cell.unload', id='last-batch', job='last', face='A', category='domestic', mass=1, volume='0.0001', actual=True)
        self.assertEqual(audit.audit(self.s.db)['faces']['A']['occupied_m3'], '60')

    def test_liquid_independent_signing_and_treatment(self):
        play(self.s, self.steps[:1])
        self.event('liquid.dispatch', id='trip', pool='PC', truck='T', facility='R', liters=35,
                   start='2043-01-01T00:00:00Z', end='2043-01-01T01:00:00Z')
        self.event('liquid.load', trip='trip', liters=30, actual=True)
        self.event('liquid.depart', trip='trip', actual=True)
        sign = self.event('liquid.sign', trip='trip', facility='R', driver_liters=25, facility_liters=15,
                          facility_witness='meter', actual=True, receipt='sign')
        self.assertEqual(sign['state'], 'pending')
        self.balances(**{'well:WC': 100, 'pool:PC': 50, 'facility:R': 15, 'truck:T': 15})
        self.event('liquid.return', 'return_not_proven', trip='trip', pool='PC', liters=6, actual=True)
        self.event('liquid.return', trip='trip', pool='PC', liters=5, actual=True)
        self.event('liquid.reconcile', trip='trip', signature='sign', position='facility:R', liters=4, witness='second meter', actual=True)
        self.event('liquid.reconcile', trip='trip', signature='sign', position='loss', liters=6, witness='loss witness', actual=True)
        self.event('liquid.treat', facility='R', liters=12, actual=True)
        self.balances(**{'well:WC': 100, 'pool:PC': 55, 'facility:R': 7, 'truck:T': 0, 'treated:R': 12, 'loss:raw': 6})

    def test_gas_independent_limits_and_state_change(self):
        play(self.s, self.steps[:1])
        fixture = next(row['data'] for row in self.steps if row['op'] == 'gas.configure')
        config = {k: fixture[k] for k in ('wells','branches','flares')}
        self.event('gas.configure', existing_layers={'LG': {'bottom': 0, 'top': 2000, 'basis': 'opening-profile'}}, **config)
        obs = dict(layer='LG', geometry=1, screen_low=300, screen_high=800, mouth_mm=2000, depth_mm=2000, vacuum_pa=10,
                   methane='0.5', oxygen='0.02', other='0.48', liquid_mm=0)
        limited = self.event('gas.observe', well='GA', **obs)
        self.assertEqual(limited['state'], 'limited')
        stopped = self.event('gas.observe', well='GB', **{**obs, 'liquid_mm': 21})
        self.assertEqual(stopped['state'], 'stopped')
        self.event('gas.group', 'well_capacity', id='excess', window='a', requests={'GA': '20.0001'})
        self.event('gas.group', id='group', window='a', requests={'GA': 20})
        self.event('gas.extract', well='GA', group='group', window='a', sl=1, condensate_liters=0, liquid_mm=0,
                   methane='0.5', oxygen='0.06', other='0.44', actual=True)
        self.assertEqual(self.state()['grant']['group:GA']['remaining'], 0)

    def test_late_rain_and_failed_correction_preserve_pumped_water(self):
        self.fixture_prefix('liquid.pump-plan', id='lower-A')
        self.event('liquid.pump-plan', id='drain', well='WA', pool='PA', pump='P1', liters=110)
        self.event('liquid.pump', plan='drain', generation=1, liters=110, actual=True)
        previous = self.state()['rain']['rain-damaged']
        shift = self.state()['shift']['A:damaged']
        old_seq = len(audit.audit(self.s.db)['commands'])
        self.event('liquid.accrue', face='A', shift='damaged', start=shift['start'], end=shift['end'], production_per_kg=0,
                   rain=[{'id': 'rain-damaged', 'start': previous['start'], 'end': previous['end'], 'mm': 1, 'replaces': previous['evidence']}])
        current = self.state()['rain']['rain-damaged']
        self.event('liquid.reconcile', 'insufficient_liquid', rain='rain-damaged', position='well:WA', witness='check',
                   source_evidence=current['evidence'], actual=True)
        self.assertNotIn('rain-damaged', audit.snapshot(self.s.db, seq=old_seq).get('rain_difference', {}))
        self.assertEqual(self.state()['rain_difference']['rain-damaged']['state'], 'pending')
        self.balances(**{'well:WA': 0, 'pool:PA': 130})

    def test_damaged_drain_collects_before_recovery(self):
        self.fixture_prefix('cell.claim', id='un-A')
        self.event('liquid.drain-fault', well='WA')
        self.event('liquid.accrue', face='A', shift='storm', start='2043-01-01T00:00:00Z', end='2043-01-01T00:02:00Z', production_per_kg=0,
                   rain=[dict(id='bare', start='2043-01-01T00:01:00Z', end='2043-01-01T00:02:00Z', mm=3)])
        self.balances(**{'exception:holding': 30, 'well:WA': 30})
        self.event('liquid.drain-test', 'old_drain_generation', well='WA', generation=1, passed=True, actual=True)
        self.event('liquid.drain-test', well='WA', generation=2, passed=True, actual=True)
        result = self.event('liquid.collect', origin='rain:bare', liters=30, actual=True)
        self.event('liquid.inspect', well='WA', mm=60, generation=2, balance_seq=result['seq'])
        self.assertEqual(self.state()['face']['A']['state'], 'open')
        self.balances(**{'exception:holding': 0, 'well:WA': 60})

    def test_low_head_repair_accepts_first_new_sample(self):
        self.fixture_prefix('gas.repair', well='GA')
        self.event('liquid.pump-plan', id='before-repair', well='WG', pool='PG', pump='P3', liters=5)
        result = self.event('liquid.pump', plan='before-repair', generation=1, liters=5, actual=True)
        self.event('liquid.inspect', well='WG', mm=50, generation=1, balance_seq=result['seq'])
        repair = self.event('gas.repair', well='GA', screen_low=900, screen_high=1400, condensate_liters=10,
                            actual=True, receipt='first-repair')
        self.event('gas.observe', well='GA', repair_generation=1, layer='LG', geometry=2, screen_low=900,
                   screen_high=1400, mouth_mm=2000, depth_mm=2000, liquid_mm=0, vacuum_pa=10,
                   methane='0.5', oxygen='0.01', other='0.49')
        self.event('liquid.inspect', well='WG', mm=60, generation=1, balance_seq=repair['seq'])
        result = self.event('gas.restore', well='GA', repair='first-repair')
        self.assertEqual(result['state'], 'available')
        self.balances(**{'well:WG': 60})

    def test_survey_scope_and_evidence_leaves(self):
        self.fixture_prefix('gas.configure')
        face = self.state()['face']['G']
        self.event('cell.inspect', face='G', scope='liner', ok=False, replaces=face['liner']['evidence'])
        bad = self.event('cell.survey', face='G', bounds=[{'layer': 'LA', 'bottom': 0, 'top': 1600}],
                         actual=True, receipt='wrong-range')
        self.assertEqual(bad['state'], 'pending')
        self.assertEqual(self.state()['layer']['LG']['top'], '2000')
        self.event('cell.survey', face='G', bounds=[{'layer': 'LG', 'bottom': 0, 'top': 1600}], replaces='wrong-range',
                   actual=True, receipt='correct-range')
        self.event('cell.survey', 'evidence_not_current', face='G', bounds=[{'layer': 'LG', 'bottom': 0, 'top': 1500}],
                   replaces='wrong-range', actual=True)
        report = audit.audit(self.s.db)
        self.assertTrue(report['consistent'])
        self.assertEqual(report['faces']['G']['occupied_m3'], '16')
        self.assertEqual(report['faces']['G']['received_kg'], '100')
        self.assertIn('liner_unverified', report['faces']['G']['reasons'])

    def test_facility_expiry_and_full_return(self):
        play(self.s, self.steps[:1])
        self.event('liquid.dispatch', id='trip', pool='PC', truck='T', facility='R', liters=20,
                   start='2043-01-01T00:00:00Z', end='2043-01-01T01:00:00Z')
        self.event('liquid.load', trip='trip', liters=20, actual=True)
        self.event('liquid.depart', trip='trip', actual=True)
        self.event('liquid.qualify', facility='R', qualified=False)
        self.event('liquid.pump-plan', id='fill', well='WC', pool='PC', pump='P2', liters=40)
        self.event('liquid.pump', plan='fill', generation=1, liters=40, actual=True)
        self.event('liquid.return', 'destination_full', trip='trip', pool='PC', liters=20, actual=True)
        self.event('liquid.sign', trip='trip', facility='R', driver_liters=20, facility_liters=20,
                   facility_witness='unqualified meter', actual=True, receipt='failed-sign')
        self.balances(**{'pool:PC': 100, 'truck:T': 20, 'facility:R': 0})
        self.event('liquid.reconcile', 'facility_unqualified', trip='trip', liters=20, position='facility:R',
                   signature='failed-sign', witness='check', actual=True)
        result = self.event('liquid.reconcile', trip='trip', liters=20, position='pool:PN',
                            signature='failed-sign', witness='tank recheck', actual=True)
        self.assertEqual(result['state'], 'closed')
        self.balances(**{'pool:PC': 100, 'pool:PN': 20, 'truck:T': 0, 'facility:R': 0})

    def test_late_cover_correction_preserves_original_decision(self):
        self.fixture_prefix('cell.damage', face='A')
        initial = next(step['data'] for step in self.steps if step['op'] == 'cell.cover')
        original = self.state()['rain']['rain-covered']
        old_seq = len(audit.audit(self.s.db)['commands'])
        self.event('cell.cover', face='A', layer='LA', mass=5, volume=1, actual=True,
                   replaces=initial['receipt'], at='2042-01-01T00:35:00Z')
        old = audit.audit(self.s.db, seq=old_seq)
        self.assertEqual(old['faces']['A']['cover_m3'], '1')
        self.assertNotIn('rain-covered', old['pending']['rain_difference'])
        updated = self.state()['rain_difference']['rain-covered']
        self.assertEqual(updated['revised'], '100')
        self.assertEqual(original['credited'], '20')
        self.assertEqual(self.state()['face']['A']['state'], 'restricted')
        self.balances(**{'well:WA': 30, 'pool:PA': 20})

    def test_wrong_face_compaction_then_new_bare_layer(self):
        self.fixture_prefix('liquid.accrue', shift='covered')
        self.event('cell.claim', id='B-compact', face='B', kind='compact', crew='crew', equipment='E', channels=['lane-B'])
        self.event('cell.compact', 'batch_wrong_face', job='B-compact', face='B', batch='BA', layer='LB', mass=100,
                   loose=25, volume=20, actual=True)
        self.event('cell.claim', id='A-unload', face='A', kind='unload', crew='crew', equipment='truck', channels=['lane-A'],
                   category='domestic', volume=5)
        self.event('cell.claim', 'resource_conflict', id='A-blocked', face='A', kind='compact', crew='other', equipment='machine',
                   channels=['lane-A'])
        self.event('cell.unload', id='second', job='A-unload', face='A', category='domestic', mass=20, volume=5, actual=True)
        self.event('cell.finish', id='A-unload', state='cancelled')
        self.event('cell.claim', id='A-compact', face='A', kind='compact', crew='crew', equipment='machine', channels=['lane-A'])
        self.event('cell.compact', job='A-compact', face='A', batch='second', layer='LA2', mass=20, loose=5, volume=4, actual=True)
        self.assertEqual(self.state()['face']['A']['coverage'], 'bare')
        self.assertEqual(self.state()['layer']['LA2']['bottom'], '2000')
        self.event('liquid.accrue', face='A', shift='bare', start='2043-01-01T00:08:00Z', end='2043-01-01T00:09:00Z',
                   production_per_kg=0, rain=[dict(id='new-bare', start='2043-01-01T00:08:00Z', end='2043-01-01T00:09:00Z', mm=10)])
        self.balances(**{'well:WA': 130})
        self.assertEqual(audit.audit(self.s.db)['faces']['A']['occupied_m3'], '25')
