"""成组总表读数（gas meter-group / meter-settle）离线 SQLite 回归。

所有用例都走生产命令受理入口 ``Store.execute('gas.<action>', data)``
（与 ``python -m landfill_ops gas <action> --file`` 同一入口），并用
``landfill_ops.audit.audit`` 在提交序号截止点复核窗口守恒。

选定的默认做法是“归属延后到结清冻结”：入账只确认总表燃烧事实并占住
燃烧额度，候选来源的试算归属不扣份额；新具名回执按全局可行性裁决；
``gas meter-settle`` 才把分摊冻结到每条读数及其份额。
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from landfill_ops import audit
from landfill_ops.meter import max_flow_feasible
from landfill_ops.store import Store, q

ROOT = Path(__file__).resolve().parents[1]


def iso(minute, second=0):
    return f'2044-01-01T00:{minute:02d}:{second:02d}Z'


def configure_world(store, flare_capacity='1000', branch_capacity='1000'):
    """两口井 A/B 各已抽采 10 标准升，同一火炬 F、窗口 W，稳定段 STAB-W。"""
    def run(op, payload):
        result = store.execute(op, payload)
        assert result['accepted'], (op, payload.get('request'), result)
        return result

    run('liquid.configure', {'request': 'cfg-liquid', 'at': iso(0), 'wells': {
        'SA': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 80,
               'recover_mm': 60, 'tolerance_mm': 0, 'drain_ok': True,
               'opening': {'origin': 'opening-SA', 'liters': 0}},
        'SB': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 80,
               'recover_mm': 60, 'tolerance_mm': 0, 'drain_ok': True,
               'opening': {'origin': 'opening-SB', 'liters': 0}}}})
    gas_well = lambda sump: {'layer': 'LG', 'branch': 'J', 'sump': sump,
                             'margin_mm': 50, 'oxygen_limit': '0.02', 'oxygen_stop': '0.05',
                             'liquid_stop': 20, 'vacuum_min': 1, 'vacuum_max': 100,
                             'max_sl': 100, 'limited_sl': 20}
    run('gas.configure', {'request': 'cfg-gas', 'at': iso(1),
                         'existing_layers': {'LG': {'bottom': 0, 'top': 2000,
                                                    'basis': 'opening-profile'}},
                         'flares': {'F': {'capacity': flare_capacity}},
                         'branches': {'J': {'flare': 'F', 'capacity': branch_capacity}},
                         'wells': {'A': gas_well('SA'), 'B': gas_well('SB')}})
    observation = dict(layer='LG', geometry=1, repair_generation=0, mouth_mm=2000,
                       depth_mm=2000, screen_low=300, screen_high=800, vacuum_pa=10,
                       methane='0.5', oxygen='0.01', other='0.49', liquid_mm=0)
    run('gas.observe', {'request': 'obs-A', 'at': iso(2), 'well': 'A', **observation})
    run('gas.observe', {'request': 'obs-B', 'at': iso(3), 'well': 'B', **observation})
    run('gas.group', {'request': 'grp-ab', 'at': iso(4), 'id': 'GEX',
                      'window': 'W', 'requests': {'A': 10, 'B': 10}})
    run('gas.extract', {'request': 'ext-A', 'at': iso(5), 'well': 'A', 'group': 'GEX',
                         'window': 'W', 'sl': 10, 'liquid_mm': 0,
                         'condensate_liters': 0, 'methane': '0.5', 'oxygen': '0.01',
                         'other': '0.49', 'receipt': 'SHARE-A'})
    run('gas.extract', {'request': 'ext-B', 'at': iso(6), 'well': 'B', 'group': 'GEX',
                         'window': 'W', 'sl': 10, 'liquid_mm': 0,
                         'condensate_liters': 0, 'methane': '0.5', 'oxygen': '0.01',
                         'other': '0.49', 'receipt': 'SHARE-B'})
    run('gas.flare-receipt', {'request': 'ignite', 'at': iso(10), 'flare': 'F',
                              'window': 'W', 'kind': 'ignite', 'receipt': 'IGN-W'})
    run('gas.flare-receipt', {'request': 'stable', 'at': iso(11), 'flare': 'F',
                              'window': 'W', 'kind': 'stable', 'receipt': 'STAB-W'})


def reading(receipt, sl, candidates, minute=12, at=None, interval='STAB-W'):
    return {'receipt': receipt, 'at': at or iso(minute), 'interval': interval,
            'sl': sl, 'candidates': candidates}


def base_readings():
    """验收用两条合格读数：R1=10（A/B 皆可），R2=5（只能 A）。"""
    return [reading('MR1', 10, ['SHARE-A', 'SHARE-B'], minute=12),
            reading('MR2', 5, ['SHARE-A'], minute=13)]


def group_payload(readings=None, gid='G1', request='mg-1', at=iso(20), flare='F', window='W'):
    return {'request': request, 'at': at, 'id': gid, 'flare': flare, 'window': window,
            'readings': readings if readings is not None else base_readings()}


def unburned(receipt, share, sl, minute=25, request=None):
    return {'request': request or ('ub-' + receipt), 'at': iso(minute), 'flare': 'F',
            'window': 'W', 'kind': 'unburned', 'share': share, 'sl': sl, 'receipt': receipt}


class MeterGroupAcceptance(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.store = Store(self.path)
        self.store.init()
        self.addCleanup(self.store.db.close)

    def audit_at(self, seq):
        return audit.audit(self.store.db, seq=seq)

    def test_main_scenario_three_checkpoints_reopen_and_settle(self):
        configure_world(self.store)
        payload = group_payload()

        # 1) 成组受理：两条全部入账，窗口已燃 15、待核 5。
        reply = self.store.execute('gas.meter-group', payload)
        self.assertTrue(reply['accepted'], reply)
        self.assertEqual(reply['state'], 'accepted')
        self.assertEqual(reply['total'], '15')
        seq_group = reply['seq']

        before_receipt = self.audit_at(seq_group)
        self.assertTrue(before_receipt['consistent'], before_receipt['differences'])
        mw = before_receipt['gas_meter_windows_sl']['F:W']
        self.assertEqual(mw, {
            'extracted': '20', 'burned_named': '0', 'unburned_named': '0',
            'burned_meter': '15', 'frozen_meter': '0', 'unfrozen_meter': '15',
            'share_pending': '20', 'outstanding': '5'})
        # 逐来源账面此刻只有实际抽采，总表量尚未归属扣减。
        self.assertEqual(before_receipt['gas_windows_sl']['F:W'],
                         {'extracted': '20', 'burned': '0', 'unburned': '0', 'pending': '20'})
        group_view = next(g for g in before_receipt['gas_meter_groups'] if g['id'] == 'G1')
        self.assertEqual(group_view['state'], 'open')
        self.assertIsNone(group_view['settlement_seq'])
        self.assertTrue(all(r['frozen_allocation'] is None for r in group_view['readings']))
        # 试算归属存在且可行，但明确标注为试算、不落账。
        trial = {r['receipt']: r['trial_allocation'] for r in group_view['readings']}
        self.assertEqual(sum(q(x['sl']) for x in trial['MR1']), 10)
        self.assertEqual(sum(q(x['sl']) for x in trial['MR2']), 5)
        self.assertTrue(all(r['trial_feasible'] for r in group_view['readings']))
        shown = audit.show(self.store.db, 'gas', key='G1')
        self.assertIn('meter_group', shown['objects'])

        # 2) 重开 SQLite，重送同一组请求 -> 取回原结果（含原序号）。
        with Store(self.path) as reopened:
            reopened.init()
            replay = reopened.execute('gas.meter-group', dict(payload))
            self.assertEqual(replay, reply)

            # 换组号、换请求，但沿用已入账的计量身份 -> 拒绝且不再扣量。
            stolen = reopened.execute('gas.meter-group',
                                      group_payload(gid='G2', request='mg-resend-other'))
            self.assertFalse(stolen['accepted'])
            self.assertIn('meter_identity_used', stolen['reasons'])

            report = audit.audit(reopened.db)
            self.assertTrue(report['consistent'], report['differences'])
            self.assertEqual(report['gas_meter_windows_sl']['F:W']['burned_meter'], '15')
            self.assertEqual(len(report['gas_meter_groups']), 1)
            self.assertTrue(any(c['request'] == 'mg-resend-other'
                                and c['result']['accepted'] is False
                                and 'meter_identity_used' in c['result']['reasons']
                                for c in report['commands']))

            # 3) 走原来的火炬回执入口申报 A 有 5 升未燃。
            #    归属未冻结：保留 R2 在 A 的 5，把 R1 全归 B，全局可行 -> 受理。
            unburn = reopened.execute('gas.flare-receipt', unburned('UB-A-5', 'SHARE-A', 5))
            self.assertTrue(unburn['accepted'], unburn)
            seq_unburn = unburn['seq']

            after_receipt = audit.audit(reopened.db, seq=seq_unburn)
            self.assertTrue(after_receipt['consistent'], after_receipt['differences'])
            mw2 = after_receipt['gas_meter_windows_sl']['F:W']
            self.assertEqual(mw2['extracted'], '20')
            self.assertEqual(mw2['burned_meter'], '15')
            self.assertEqual(mw2['unburned_named'], '5')
            self.assertEqual(mw2['frozen_meter'], '0')
            self.assertEqual(mw2['outstanding'], '0')
            self.assertEqual(after_receipt['gas_windows_sl']['F:W'],
                             {'extracted': '20', 'burned': '0', 'unburned': '5', 'pending': '15'})
            shares = audit.snapshot(reopened.db)['gas_share']
            self.assertEqual(q(shares['SHARE-A']['remaining']), 5)
            self.assertEqual(q(shares['SHARE-B']['remaining']), 10)

            # 4) 值班员结清来源：自动冻结到每条读数及其份额。
            settled = reopened.execute('gas.meter-settle',
                                        {'request': 'settle-1', 'at': iso(30), 'group': 'G1'})
            self.assertTrue(settled['accepted'], settled)
            self.assertEqual(settled['state'], 'settled')
            seq_settle = settled['seq']
            # 冻结结果必须是让 A 未燃回执成立的那种归属：R2->A5，R1->B10。
            self.assertEqual({line['share']: q(line['sl'])
                              for line in settled['allocations']['MR2']}, {'SHARE-A': q(5)})
            self.assertEqual({line['share']: q(line['sl'])
                              for line in settled['allocations']['MR1']}, {'SHARE-B': q(10)})

            after_settle = audit.audit(reopened.db, seq=seq_settle)
            self.assertTrue(after_settle['consistent'], after_settle['differences'])
            mw3 = after_settle['gas_meter_windows_sl']['F:W']
            self.assertEqual(mw3, {
                'extracted': '20', 'burned_named': '0', 'unburned_named': '5',
                'burned_meter': '15', 'frozen_meter': '15', 'unfrozen_meter': '0',
                'share_pending': '0', 'outstanding': '0'})
            self.assertEqual(after_settle['gas_windows_sl']['F:W'],
                             {'extracted': '20', 'burned': '15', 'unburned': '5', 'pending': '0'})
            # 结清只落实来源：不新增已燃事实（火炬窗口燃烧量仍为组入账时的 15），
            # 也不产生新的火炬回执。
            settled_state = audit.snapshot(reopened.db)
            self.assertEqual(q(settled_state['flare_window']['F:W']['burned']), 15)
            self.assertEqual(len(settled_state['flare_receipt']), 3)  # ignite/stable/unburned
            gv3 = next(g for g in after_settle['gas_meter_groups'] if g['id'] == 'G1')
            self.assertEqual(gv3['state'], 'settled')
            self.assertEqual(gv3['settlement_seq'], seq_settle)
            frozen = {r['receipt']: r['frozen_allocation'] for r in gv3['readings']}
            self.assertEqual({line['share']: line['sl'] for line in frozen['MR1']},
                             {'SHARE-B': '10'})
            self.assertEqual({line['share']: line['sl'] for line in frozen['MR2']},
                             {'SHARE-A': '5'})
            # 已结清读数不再提供试算归属，只保留冻结销账。
            self.assertTrue(all(r['trial_allocation'] is None for r in gv3['readings']))

            # 5) 重复办理结清：同请求取回原结果；新请求不重复扣气。
            again = reopened.execute('gas.meter-settle',
                                     {'request': 'settle-1', 'at': iso(30), 'group': 'G1'})
            self.assertEqual(again, settled)
            repeat = reopened.execute('gas.meter-settle',
                                     {'request': 'settle-2', 'at': iso(31), 'group': 'G1'})
            self.assertTrue(repeat['accepted'], repeat)
            self.assertEqual(repeat['state'], 'settled')
            self.assertTrue(repeat['repeated'])
            final_report = audit.audit(reopened.db)
            self.assertTrue(final_report['consistent'], final_report['differences'])
            self.assertEqual(final_report['gas_windows_sl']['F:W']['pending'], '0')

            # 已冻结分摊不能被新的结清请求挪动。
            conflict = reopened.execute('gas.meter-settle', {'request': 'settle-bad', 'at': iso(32),
                                       'group': 'G1', 'allocations': {
                                           'MR1': [{'share': 'SHARE-A', 'sl': 10}],
                                           'MR2': [{'share': 'SHARE-A', 'sl': 5}]}})
            self.assertFalse(conflict['accepted'])
            self.assertIn('meter_settled', conflict['reasons'])
            self.assertTrue(audit.audit(reopened.db)['consistent'])


class MeterGroupRejection(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.store = Store(self.path)
        self.store.init()
        self.addCleanup(self.store.db.close)

    def test_extra_forced_a_reading_rejects_whole_group(self):
        configure_world(self.store)
        readings = base_readings() + [reading('MR3', 6, ['SHARE-A'], minute=14)]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=readings, request='mg-bad3'))
        self.assertFalse(reply['accepted'])
        self.assertEqual(reply['reasons'], ['meter_attribution_infeasible'])

        state = audit.snapshot(self.store.db)
        self.assertEqual(state.get('meter_group', {}), {})
        self.assertEqual(state.get('meter_reading', {}), {})
        # 燃烧额度与份额余额均未被占用。
        self.assertEqual(q(state['flare_window']['F:W']['burned']), 0)
        self.assertEqual(q(state['gas_share']['SHARE-A']['remaining']), 10)
        self.assertEqual(q(state['gas_share']['SHARE-B']['remaining']), 10)

        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_meter_windows_sl'], {})
        self.assertEqual(report['gas_windows_sl']['F:W'],
                         {'extracted': '20', 'burned': '0', 'unburned': '0', 'pending': '20'})
        rejected = [c for c in report['commands'] if c['request'] == 'mg-bad3']
        self.assertEqual(len(rejected), 1)
        self.assertFalse(rejected[0]['result']['accepted'])

    def test_reading_at_stable_end_rejected(self):
        configure_world(self.store)
        # 熄火发生在 00:15，段结束时刻即 00:15；结束时刻本身不算在段内。
        self.store.execute('gas.flare-receipt', {'request': 'extinguish', 'at': iso(15),
                                                  'flare': 'F', 'window': 'W', 'kind': 'extinguish',
                                                  'receipt': 'EXG-W'})
        readings = [reading('MR1', 10, ['SHARE-A', 'SHARE-B'], at=iso(15)), base_readings()[1]]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=readings, request='mg-boundary'))
        self.assertFalse(reply['accepted'])
        self.assertIn('outside_stable_interval', reply['reasons'])
        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_meter_windows_sl'], {})
        state = audit.snapshot(self.store.db)
        self.assertNotIn('meter_group', state)

    def test_candidate_time_and_interval_rules(self):
        configure_world(self.store)
        # 实测时刻早于候选份额的抽采时刻 -> 拒绝。
        early = [reading('MR1', 10, ['SHARE-A', 'SHARE-B'], at=iso(4)), base_readings()[1]]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=early, request='mg-early'))
        self.assertFalse(reply['accepted'])
        self.assertIn('extraction_after_reading', reply['reasons'])

        # 不存在的稳定段身份 -> 拒绝。
        bad_interval = [reading('MR1', 10, ['SHARE-A', 'SHARE-B'], interval='NOPE'),
                        base_readings()[1]]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=bad_interval, request='mg-interval'))
        self.assertFalse(reply['accepted'])
        self.assertIn('stable_interval_missing', reply['reasons'])

        # 候选清单引用未入账份额 -> 业务拒绝。
        ghost = [reading('MR1', 10, ['SHARE-GHOST']), base_readings()[1]]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=ghost, request='mg-ghost'))
        self.assertFalse(reply['accepted'])
        self.assertIn('unknown_entity', reply['reasons'])
        self.assertTrue(audit.audit(self.store.db)['consistent'])

    def test_window_burn_capacity_counts_named_burn_and_meter(self):
        # 火炬额度 20：够抽采计划 20 入账；但具名燃烧 10 之后，
        # 总表组 15 会使窗口燃烧合计 25 > 20 -> 整组拒绝，额度不被占用。
        configure_world(self.store, flare_capacity='20')
        named = self.store.execute('gas.flare-receipt', {
            'request': 'burn-named', 'at': iso(12), 'flare': 'F', 'window': 'W',
            'kind': 'burn', 'share': 'SHARE-A', 'interval': 'STAB-W', 'sl': 10,
            'receipt': 'BURN-NAMED'})
        self.assertTrue(named['accepted'], named)
        readings = [reading('MR1', 15, ['SHARE-B'], minute=13)]
        reply = self.store.execute('gas.meter-group',
                                   group_payload(readings=readings, gid='G1', request='mg-cap'))
        self.assertFalse(reply['accepted'])
        self.assertIn('flare_capacity', reply['reasons'])
        state = audit.snapshot(self.store.db)
        self.assertEqual(q(state['flare_window']['F:W']['burned']), 10)
        self.assertEqual(state.get('meter_group', {}), {})
        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])


class FrozenSettlementAndNamedReceipts(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.store = Store(self.path)
        self.store.init()
        self.addCleanup(self.store.db.close)

    def test_frozen_example_split_exhausts_a_and_blocks_unburned(self):
        """结清时冻结示例分摊（R1=A5+B5，R2=A5）后，A 已用尽。

        再凭原火炬回执入口申报 A 5 升未燃必须退回；窗口仍有 5 升待核；
        B 尚余 5，其未燃回执可受理，最终待核归零。
        """
        configure_world(self.store)
        self.store.execute('gas.meter-group', group_payload())
        settled = self.store.execute('gas.meter-settle', {'request': 'settle-split', 'at': iso(21),
                                   'group': 'G1', 'allocations': {
                                       'MR1': [{'share': 'SHARE-A', 'sl': '5'},
                                               {'share': 'SHARE-B', 'sl': '5'}],
                                       'MR2': [{'share': 'SHARE-A', 'sl': '5'}]}})
        self.assertTrue(settled['accepted'], settled)
        state = audit.snapshot(self.store.db)
        self.assertEqual(q(state['gas_share']['SHARE-A']['remaining']), 0)
        self.assertEqual(q(state['gas_share']['SHARE-B']['remaining']), 5)

        with Store(self.path) as reopened:
            rejected = reopened.execute('gas.flare-receipt', unburned('UB-A-5', 'SHARE-A', 5))
            self.assertFalse(rejected['accepted'])
            self.assertIn('gas_source_exhausted', rejected['reasons'])

            report = audit.audit(reopened.db)
            self.assertTrue(report['consistent'], report['differences'])
            mw = report['gas_meter_windows_sl']['F:W']
            self.assertEqual(mw['burned_meter'], '15')
            self.assertEqual(mw['frozen_meter'], '15')
            self.assertEqual(mw['unburned_named'], '0')
            self.assertEqual(mw['outstanding'], '5')
            self.assertEqual(report['gas_windows_sl']['F:W'],
                             {'extracted': '20', 'burned': '15', 'unburned': '0', 'pending': '5'})

            accepted_b = reopened.execute('gas.flare-receipt', unburned('UB-B-5', 'SHARE-B', 5,
                                                                         minute=26))
            self.assertTrue(accepted_b['accepted'], accepted_b)
            final = audit.audit(reopened.db)
            self.assertTrue(final['consistent'], final['differences'])
            self.assertEqual(final['gas_meter_windows_sl']['F:W']['outstanding'], '0')
            self.assertEqual(final['gas_windows_sl']['F:W'],
                             {'extracted': '20', 'burned': '15', 'unburned': '5', 'pending': '0'})

    def test_open_attribution_uses_global_feasibility_not_trial_residual(self):
        """归属未冻结时，新回执按“所有读数仍能兑现”裁决。

        A 上有强制的 R2=5：A 未燃 6 会使 A 总需求 11>10，必须拒绝；
        A 未燃 4 可行（R2 取 5，R1 可分流 A1+B9），受理后结清仍守恒。
        """
        configure_world(self.store)
        self.store.execute('gas.meter-group', group_payload())

        too_big = self.store.execute('gas.flare-receipt',
                                     unburned('UB-A-BIG', 'SHARE-A', 6, minute=25))
        self.assertFalse(too_big['accepted'])
        self.assertIn('meter_attribution_infeasible', too_big['reasons'])

        okay = self.store.execute('gas.flare-receipt',
                                  unburned('UB-A-4', 'SHARE-A', 4, minute=26))
        self.assertTrue(okay['accepted'], okay)
        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])
        mw = report['gas_meter_windows_sl']['F:W']
        self.assertEqual((mw['unburned_named'], mw['outstanding']), ('4', '1'))

        settled = self.store.execute('gas.meter-settle',
                                     {'request': 'settle-auto', 'at': iso(30), 'group': 'G1'})
        self.assertTrue(settled['accepted'], settled)
        final = audit.audit(self.store.db)
        self.assertTrue(final['consistent'], final['differences'])
        # 15 升总表全部冻结到读数份额，4 升具名未燃；A 上尚余 1 升待核。
        self.assertEqual(final['gas_meter_windows_sl']['F:W']['outstanding'], '1')
        self.assertEqual(final['gas_windows_sl']['F:W'],
                         {'extracted': '20', 'burned': '15', 'unburned': '4', 'pending': '1'})
        # 冻结分摊严格满足候选限制与读数总量。
        for rid, lines in settled['allocations'].items():
            target = next(r for r in base_readings() if r['receipt'] == rid)
            self.assertEqual(sum(q(line['sl']) for line in lines), q(target['sl']))
            self.assertTrue(all(line['share'] in target['candidates'] for line in lines))

    def test_settle_plan_must_leave_other_open_groups_feasible(self):
        """冻结一组时，窗口里其他未冻结读数仍须可兑现；否则整次结清拒绝。"""
        configure_world(self.store)
        self.store.execute('gas.meter-group', group_payload())  # G1: R1=10[A,B], R2=5[A]
        # G2 一条只能来自 A 的 2 升：与 G1 联合可行（A 强制 5+2=7 <= 10）。
        g2 = self.store.execute('gas.meter-group', group_payload(
            readings=[reading('MR3', 2, ['SHARE-A'], minute=14)],
            gid='G2', request='mg-g2', at=iso(21)))
        self.assertTrue(g2['accepted'], g2)

        # 把 G1 按示例分摊冻结会占满 A（R1 A5+B5、R2 A5 -> A 共 10），
        # G2 的 R3=2 被迫落空 -> 结清拒绝，G1 仍开放、份额不扣。
        bad_settle = self.store.execute('gas.meter-settle', {'request': 'settle-bad-plan', 'at': iso(22),
                                        'group': 'G1', 'allocations': {
                                            'MR1': [{'share': 'SHARE-A', 'sl': '5'},
                                                    {'share': 'SHARE-B', 'sl': '5'}],
                                            'MR2': [{'share': 'SHARE-A', 'sl': '5'}]}})
        self.assertFalse(bad_settle['accepted'])
        self.assertIn('meter_attribution_infeasible', bad_settle['reasons'])
        state = audit.snapshot(self.store.db)
        self.assertEqual(state['meter_group']['G1']['state'], 'open')
        self.assertIsNone(state['meter_group']['G1']['settlement'])
        self.assertEqual(q(state['gas_share']['SHARE-A']['remaining']), 10)

        # 可行的冻结（R2->A5、R1->B10，A 余 5 留给 G2 的 R3）-> 受理。
        good_settle = self.store.execute('gas.meter-settle', {'request': 'settle-good', 'at': iso(23),
                                         'group': 'G1', 'allocations': {
                                             'MR1': [{'share': 'SHARE-B', 'sl': '10'}],
                                             'MR2': [{'share': 'SHARE-A', 'sl': '5'}]}})
        self.assertTrue(good_settle['accepted'], good_settle)
        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])
        mw = report['gas_meter_windows_sl']['F:W']
        self.assertEqual(mw['burned_meter'], '17')       # 15 + 2
        self.assertEqual(mw['frozen_meter'], '15')        # 只冻结了 G1
        self.assertEqual(mw['unfrozen_meter'], '2')       # G2 仍待归属

    def test_old_window_without_meter_ledger_keeps_original_flow(self):
        """旧库/没有总表账的窗口：具名燃烧与未燃仍走原余额流程。"""
        configure_world(self.store)
        burn = self.store.execute('gas.flare-receipt', {
            'request': 'old-burn', 'at': iso(12), 'flare': 'F', 'window': 'W',
            'kind': 'burn', 'share': 'SHARE-A', 'interval': 'STAB-W', 'sl': 3,
            'receipt': 'OLD-BURN'})
        self.assertTrue(burn['accepted'], burn)
        over = self.store.execute('gas.flare-receipt', unburned('OLD-UB', 'SHARE-A', 8, minute=13))
        self.assertFalse(over['accepted'])
        self.assertIn('gas_source_exhausted', over['reasons'])
        okay = self.store.execute('gas.flare-receipt', unburned('OLD-UB2', 'SHARE-A', 7, minute=14))
        self.assertTrue(okay['accepted'], okay)
        report = audit.audit(self.store.db)
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_meter_windows_sl'], {})
        self.assertEqual(report['gas_windows_sl']['F:W'],
                         {'extracted': '20', 'burned': '3', 'unburned': '7', 'pending': '10'})


class FlowSolver(unittest.TestCase):
    def test_forced_candidate_capacity(self):
        ok, assignment = max_flow_feasible(
            [('R1', q(10), ['A', 'B']), ('R2', q(5), ['A'])], {'A': q(10), 'B': q(10)})
        self.assertTrue(ok)
        self.assertEqual(sum(assignment['R1'].values(), q(0)), 10)
        self.assertEqual(assignment['R2'], {'A': q(5)})

        ok, _ = max_flow_feasible(
            [('R1', q(10), ['A', 'B']), ('R2', q(5), ['A']), ('R3', q(6), ['A'])],
            {'A': q(10), 'B': q(10)})
        self.assertFalse(ok)

    def test_rearrangement_after_fixed_unburned(self):
        # A 先固定扣 5 未燃后，A 只剩 5 且被 R2 强制占用，R1 必须全归 B。
        ok, assignment = max_flow_feasible(
            [('R1', q(10), ['SHARE-A', 'SHARE-B']), ('R2', q(5), ['SHARE-A'])],
            {'SHARE-A': q(5), 'SHARE-B': q(10)})
        self.assertTrue(ok)
        self.assertEqual(assignment['R2'], {'SHARE-A': q(5)})
        self.assertEqual(assignment['R1'], {'SHARE-B': q(10)})


class CliEntry(unittest.TestCase):
    def test_cli_meter_group_and_audit(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / 'cli.sqlite'
        work = Path(temp.name)

        def run(group, action, payload, name):
            req = work / f'{name}.json'
            req.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, '-B', '-m', 'landfill_ops', '--db', str(db),
                 group, action, '--file', str(req)],
                cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        run('liquid', 'configure', {'request': 'cli-cfg-l', 'at': iso(0), 'wells': {
            'SA': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 80,
                   'recover_mm': 60, 'tolerance_mm': 0, 'drain_ok': True,
                   'opening': {'origin': 'cli-oA', 'liters': 0}}}}, 'lcfg')
        run('gas', 'configure', {'request': 'cli-cfg-g', 'at': iso(1),
                                 'existing_layers': {'LG': {'bottom': 0, 'top': 2000, 'basis': 'x'}},
                                 'flares': {'F': {'capacity': 1000}},
                                 'branches': {'J': {'flare': 'F', 'capacity': 1000}},
                                 'wells': {'A': {'layer': 'LG', 'branch': 'J', 'sump': 'SA',
                                                 'margin_mm': 50, 'oxygen_limit': '0.02',
                                                 'oxygen_stop': '0.05', 'liquid_stop': 20,
                                                 'vacuum_min': 1, 'vacuum_max': 100,
                                                 'max_sl': 100, 'limited_sl': 20}}}, 'gcfg')
        obs = dict(layer='LG', geometry=1, repair_generation=0, mouth_mm=2000, depth_mm=2000,
                   screen_low=300, screen_high=800, vacuum_pa=10, methane='0.5', oxygen='0.01',
                   other='0.49', liquid_mm=0)
        run('gas', 'observe', {'request': 'cli-obs', 'at': iso(2), 'well': 'A', **obs}, 'obs')
        run('gas', 'group', {'request': 'cli-grp', 'at': iso(4), 'id': 'GEX', 'window': 'W',
                             'requests': {'A': 10}}, 'grp')
        run('gas', 'extract', {'request': 'cli-ext', 'at': iso(5), 'well': 'A', 'group': 'GEX',
                               'window': 'W', 'sl': 10, 'liquid_mm': 0, 'condensate_liters': 0,
                               'methane': '0.5', 'oxygen': '0.01', 'other': '0.49',
                               'receipt': 'SHARE-A'}, 'ext')
        run('gas', 'flare-receipt', {'request': 'cli-ign', 'at': iso(10), 'flare': 'F',
                                     'window': 'W', 'kind': 'ignite', 'receipt': 'CLI-IGN'}, 'ign')
        run('gas', 'flare-receipt', {'request': 'cli-stb', 'at': iso(11), 'flare': 'F',
                                     'window': 'W', 'kind': 'stable', 'receipt': 'CLI-STAB'}, 'stb')
        payload = {'request': 'cli-mg', 'at': iso(20), 'id': 'CLI-G1', 'flare': 'F', 'window': 'W',
                   'readings': [reading('CLI-MR1', 10, ['SHARE-A'], minute=12,
                                        interval='CLI-STAB')]}
        result = run('gas', 'meter-group', payload, 'mg')
        self.assertTrue(result['accepted'], result)
        self.assertEqual(result['total'], '10')

        proc = subprocess.run([sys.executable, '-B', '-m', 'landfill_ops', '--db', str(db),
                               'audit', '--seq', str(result['seq'])],
                              cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_meter_windows_sl']['F:W']['burned_meter'], '10')

        settle = run('gas', 'meter-settle',
                     {'request': 'cli-st', 'at': iso(30), 'group': 'CLI-G1'}, 'st')
        self.assertTrue(settle['accepted'], settle)
        self.assertEqual(settle['allocations']['CLI-MR1'],
                         [{'share': 'SHARE-A', 'sl': '10'}])


if __name__ == '__main__':
    unittest.main(verbosity=2)
