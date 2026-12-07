"""火炬未燃甲烷 60 分钟额度、成组预约与兑现衔接的临时 SQLite 用例。

运行：
    python3 -B -m unittest tests.test_gas_quota_bookings -v
    python3 -B tests/test_gas_quota_bookings.py

每个用例都在 TemporaryDirectory 下新建真实 SQLite 台账，走正式 Store 入口
（gas.quota-config / gas.booking-group / gas.booking-cancel 与原
gas.flare-receipt 链路），覆盖题述全部受理与兑现情节。
"""
import sys
import unittest
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from landfill_ops import audit, gas
from landfill_ops.store import Store


def at_iso(hour, minute=0, date='2043-01-02'):
    return f'{date}T{hour:02d}:{minute:02d}:00Z'


def when(value):
    return gas.parse_business_time(value)


def frac(text):
    return Fraction(text)


class Workbench:
    """一套最小但完整的气账：液体集液井 WG -> 气井 GA -> 支路 J -> 火炬 F。"""

    def __init__(self, path, date='2043-01-02', flare_capacity=1000, group_sl=150):
        self.path = Path(path)
        self.date = date
        self.s = Store(self.path)
        self.s.init()
        self.calls = 0
        self.s.execute('liquid.configure', {
            'request': f'liquid-config-{date}', 'at': at_iso(7, 50, date),
            'wells': {'WG': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1,
                             'limit_mm': 80, 'recover_mm': 60, 'tolerance_mm': 0,
                             'drain_ok': True,
                             'opening': {'origin': f'open-WG-{date}', 'liters': 0}}}})
        self.s.execute('gas.configure', {
            'request': f'gas-config-{date}', 'at': at_iso(7, 51, date),
            'existing_layers': {'LG': {'bottom': 0, 'top': 2000, 'basis': 'opening-profile'}},
            'flares': {'F': {'capacity': flare_capacity}},
            'branches': {'J': {'flare': 'F', 'capacity': 1000}},
            'wells': {'GA': {'layer': 'LG', 'branch': 'J', 'sump': 'WG', 'margin_mm': 50,
                             'oxygen_limit': '0.02', 'oxygen_stop': '0.05', 'liquid_stop': 20,
                             'vacuum_min': 1, 'vacuum_max': 100,
                             'max_sl': 150, 'limited_sl': 20}}})
        obs = self.s.execute('gas.observe', {
            'request': f'observe-{date}', 'at': at_iso(7, 55, date), 'well': 'GA',
            'layer': 'LG', 'geometry': 1, 'repair_generation': 0,
            'mouth_mm': 2000, 'depth_mm': 2000, 'screen_low': 300, 'screen_high': 800,
            'vacuum_pa': 10, 'methane': '0.01', 'oxygen': '0.01', 'other': '0.98',
            'liquid_mm': 0})
        assert obs['accepted'], obs
        grant = self.s.execute('gas.group', {
            'request': f'extraction-group-{date}', 'at': at_iso(7, 58, date),
            'id': 'qg', 'window': 'QW', 'requests': {'GA': group_sl}})
        assert grant['accepted'], grant

    def close(self):
        self.s.db.close()

    def reopen(self):
        """关闭并重新打开同一个 SQLite 账（模拟值班交接后重开台账）。"""
        self.s.db.close()
        self.s = Store(self.path)
        self.s.init()
        return self

    def call(self, action, clock, request=None, **data):
        self.calls += 1
        hour, minute = clock if isinstance(clock, tuple) else (clock, 0)
        payload = {'request': request or f'req-{self.calls}-{action}',
                   'at': at_iso(hour, minute, self.date), **data}
        return self.s.execute('gas.' + action, payload)

    def extract(self, receipt, sl, composition='one', clock=(8, 10)):
        """登记一份已实抽气份。composition: one=纯甲烷(比例1)，half=比例1/2。"""
        if composition == 'one':
            methane, oxygen, other = '1', '0', '0'
        elif composition == 'half':
            methane, oxygen, other = '0.5', '0.01', '0.49'
        else:
            raise ValueError(composition)
        return self.call('extract', clock, request='extract-' + receipt,
                         well='GA', group='qg', window='QW', sl=sl,
                         condensate_liters=0, liquid_mm=0,
                         methane=methane, oxygen=oxygen, other=other, receipt=receipt)

    def quota(self, limit='10', clock=(8, 20), policy='busy_aware', busy=None,
              window_minutes=60, request='quota-config'):
        return self.call('quota-config', clock, request=request, flare='F',
                         limit_methane=limit, window_minutes=window_minutes,
                         policy=policy, busy=busy or [])

    def book(self, group_id, members, clock=(8, 25), request=None, policy=None, busy=None):
        data = {'id': group_id, 'flare': 'F', 'requests': members}
        if policy is not None:
            data['policy'] = policy
        if busy is not None:
            data['busy'] = busy
        return self.call('booking-group', clock, request=request or ('booking-' + group_id), **data)

    def cancel(self, booking_id, clock=(9, 40), reason='值班员撤销冲突预约', request=None):
        return self.call('booking-cancel', clock, request=request or ('cancel-' + booking_id),
                        id=booking_id, reason=reason)

    def flare(self, kind, clock, receipt, **extra):
        return self.call('flare-receipt', clock, request='flare-' + receipt,
                         flare='F', window='QW', kind=kind, receipt=receipt, **extra)

    def snapshot(self, seq=None):
        return audit.snapshot(self.s.db, seq=seq)

    def quota_view(self, seq=None):
        return gas.quota_report(self.s.db, seq=seq)['F']

    def audit(self):
        return audit.audit(self.s.db)

    def booking(self, booking_id):
        return self.snapshot()['gas_booking'][booking_id]


def member(bid, share, sl, times, date='2043-01-02'):
    return {'id': bid, 'share': share, 'sl': sl,
            'candidates': [at_iso(h, m, date) for h, m in times]}


class GasQuotaBookings(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def wb(self, name='ledger.sqlite', **kwargs):
        work = Workbench(self.root / name, **kwargs)
        self.addCleanup(work.close)
        return work

    # ---- 题例 1：成组联合求解，整组原子，A 必须落到 11:00 -----------------
    def test_group_atomic_joint_assignment(self):
        w = self.wb('group-ok.sqlite')
        self.assertTrue(w.extract('lot-A', 10, 'one', (8, 10))['accepted'])
        self.assertTrue(w.extract('lot-B', 10, 'one', (8, 11))['accepted'])
        self.assertTrue(w.quota(limit='10')['accepted'])

        res = w.book('grp-main', [
            member('A', 'lot-A', 10, [(9, 0), (11, 0)]),
            member('B', 'lot-B', 10, [(9, 30)]),
        ], clock=(8, 30), request='group-main-request')
        self.assertTrue(res['accepted'], res)
        chosen = {b['id']: b for b in res['bookings']}
        self.assertEqual(when(chosen['A']['chosen']), when(at_iso(11, 0)))
        self.assertEqual(chosen['A']['candidate_index'], 1)
        self.assertEqual(when(chosen['B']['chosen']), when(at_iso(9, 30)))
        # 选择依据随响应返回，且列出了被淘汰的 09:00 方案及其超载原因相关排序
        options = res['selection_options']
        selected = [o for o in options if o['selected']]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]['assignment']['A'], chosen['A']['chosen'])
        self.assertIn('busy_aware', chosen['A']['basis'])
        # 入账实体时刻就是响应时刻，且组文档保存全部候选与排序
        state = w.snapshot()
        self.assertEqual(when(state['gas_booking']['A']['chosen']), when(at_iso(11, 0)))
        self.assertEqual(state['gas_booking_group']['grp-main']['feasible_assignments'], 1)
        view = w.quota_view()
        self.assertEqual(view['violations'], [])
        loads = {(e['ref']): e['methane_sl'] for e in view['occupancy']}
        self.assertEqual(loads['booking:A'], '10')
        self.assertEqual(loads['booking:B'], '10')
        report = w.audit()
        self.assertTrue(report['consistent'], report['differences'])

        # 同一情节但 A 只有 09:00 一个候选：联合无解 -> 整组退回，不留任何预约
        w2 = self.wb('group-bad.sqlite')
        self.assertTrue(w2.extract('lot-A', 10, 'one', (8, 10))['accepted'])
        self.assertTrue(w2.extract('lot-B', 10, 'one', (8, 11))['accepted'])
        w2.quota(limit='10')
        bad = w2.book('grp-bad', [
            member('A0', 'lot-A', 10, [(9, 0)]),
            member('B0', 'lot-B', 10, [(9, 30)]),
        ], clock=(8, 30), request='group-bad-request')
        self.assertFalse(bad['accepted'])
        self.assertEqual(bad['reasons'], ['booking_group_infeasible'])
        self.assertEqual(w2.snapshot().get('gas_booking', {}), {})
        self.assertNotIn('grp-bad', w2.snapshot().get('gas_booking_group', {}))
        self.assertEqual(w2.snapshot()['gas_share']['lot-A']['remaining'], '10')

        # 整组退回后没有任何“已公布时刻”：A 单独签 09:00 成功，
        # 随后逐条签 B 09:30 才会正确报错——这正是不能逐条先发 A 的原因。
        solo_a = w2.book('grp-a-solo', [member('A1', 'lot-A', 10, [(9, 0)])],
                         clock=(8, 31), request='a-solo')
        self.assertTrue(solo_a['accepted'], solo_a)
        sequential_b = w2.book('grp-b-seq', [member('B1', 'lot-B', 10, [(9, 30)])],
                               clock=(8, 32), request='b-seq')
        self.assertFalse(sequential_b['accepted'])
        self.assertEqual(sequential_b['reasons'], ['booking_group_infeasible'])
        self.assertEqual(when(w2.booking('A1')['chosen']), when(at_iso(9, 0)))

    # ---- 题例 2：繁忙时段只是决策依据；默认稳定办法选跨繁忙的 11:00 --------
    def test_busy_aware_default_policy_and_earliest_alternative(self):
        date = '2043-01-04'
        busy = [{'id': 'busy-morning', 'start': at_iso(9, 15, date),
                 'end': at_iso(10, 15, date)}]

        # 默认 busy_aware：A 的两个可行时刻中，09:00 的前向 60 分钟足迹与繁忙
        # 重叠 45 分钟，11:00 不重叠 -> 稳定选 11:00；随后 B 09:30 可签。
        w = self.wb('busy-default.sqlite', date=date)
        w.extract('lot-A', 10, 'one', (8, 10))
        w.extract('lot-B', 10, 'one', (8, 11))
        w.quota(limit='10', clock=(8, 20), busy=busy)
        res_a = w.book('grp-A', [member('A', 'lot-A', 10, [(9, 0), (11, 0)], date)],
                       clock=(8, 30), request='busy-A')
        self.assertTrue(res_a['accepted'], res_a)
        a_view = res_a['bookings'][0]
        self.assertEqual(when(a_view['chosen']), when(at_iso(11, 0, date)))
        self.assertEqual(a_view['busy_overlap_minutes'], '0')
        opt_0900 = next(o for o in res_a['selection_options']
                        if when(o['assignment']['A']) == when(at_iso(9, 0, date)))
        self.assertEqual(opt_0900['busy_overlap_minutes'], '45')
        self.assertFalse(opt_0900['selected'])
        opt_1100 = next(o for o in res_a['selection_options'] if o['selected'])
        self.assertEqual(when(opt_1100['assignment']['A']), when(at_iso(11, 0, date)))
        self.assertEqual(opt_1100['busy_overlap_minutes'], '0')

        res_b = w.book('grp-B', [member('B', 'lot-B', 10, [(9, 30)], date)],
                       clock=(8, 31), request='busy-B')
        self.assertTrue(res_b['accepted'], res_b)
        self.assertEqual(when(res_b['bookings'][0]['chosen']), when(at_iso(9, 30, date)))
        # 新请求不得私下挪动 A
        self.assertEqual(when(w.booking('A')['chosen']), when(at_iso(11, 0, date)))

        # 对照：显式 earliest（最早办结）会把 A 签在 09:00，之后 B 必须退回；
        # 两种签法都不允许移动已公布的 A。
        w2 = self.wb('busy-earliest.sqlite', date=date)
        w2.extract('lot-A', 10, 'one', (8, 10))
        w2.extract('lot-B', 10, 'one', (8, 11))
        w2.quota(limit='10', clock=(8, 20), busy=busy)
        res_ae = w2.book('grp-Ae', [member('A', 'lot-A', 10, [(9, 0), (11, 0)], date)],
                         clock=(8, 30), request='earliest-A', policy='earliest')
        self.assertTrue(res_ae['accepted'], res_ae)
        self.assertEqual(when(res_ae['bookings'][0]['chosen']), when(at_iso(9, 0, date)))
        res_be = w2.book('grp-Be', [member('B', 'lot-B', 10, [(9, 30)], date)],
                         clock=(8, 31), request='earliest-B')
        self.assertFalse(res_be['accepted'])
        self.assertEqual(res_be['reasons'], ['booking_group_infeasible'])
        self.assertEqual(when(w2.booking('A')['chosen']), when(at_iso(9, 0, date)))

        # 繁忙时段是软信息：只有一个候选且额度充足时，落在繁忙时段内也照签。
        w3 = self.wb('busy-solo.sqlite', date=date)
        w3.extract('lot-S', 10, 'one', (8, 10))
        w3.quota(limit='10', clock=(8, 20), busy=busy)
        solo = w3.book('grp-S', [member('S', 'lot-S', 10, [(9, 30)], date)],
                       clock=(8, 25), request='busy-solo')
        self.assertTrue(solo['accepted'], solo)
        self.assertEqual(when(solo['bookings'][0]['chosen']), when(at_iso(9, 30, date)))
        self.assertEqual(w3.booking('S')['status'], 'active')
        self.assertIn('繁忙时段仅作选择依据', solo['bookings'][0]['basis'])

    # ---- 题例 3：先燃后约、重开持久化、兑现接替、重复凭条幂等 --------------
    def test_burn_deduction_reopen_fulfillment_and_receipt_idempotency(self):
        date = '2043-01-05'
        w = self.wb('burn-fulfill.sqlite', date=date)
        self.assertTrue(w.extract('lot-g1', 20, 'half', (8, 10))['accepted'])   # 20 L * 1/2 = 10 CH4
        self.assertTrue(w.extract('lot-g2a', 10, 'one', (8, 11))['accepted'])  # 签 5 用
        self.assertTrue(w.extract('lot-g2b', 10, 'one', (8, 12))['accepted'])  # 签 4 用
        self.assertTrue(w.extract('lot-g3', 10, 'one', (8, 13))['accepted'])   # 追加 1 用
        self.assertTrue(w.quota(limit='10', clock=(8, 20))['accepted'])

        signed = w.book('grp-g1', [member('bk-g1', 'lot-g1', 20, [(9, 0)], date)],
                        clock=(8, 25), request='g1-full-booking')
        self.assertTrue(signed['accepted'], signed)
        self.assertEqual(signed['bookings'][0]['methane_sl'], '10')
        self.assertEqual(when(w.booking('bk-g1')['chosen']), when(at_iso(9, 0, date)))

        # 此前的有效稳定段走原火炬入口确认已燃 8 标准升
        self.assertTrue(w.flare('ignite', (8, 30), 'ig-g1')['accepted'])
        self.assertTrue(w.flare('stable', (8, 31), 'st-g1')['accepted'])
        burned = w.flare('burn', (8, 32), 'burn-g1-8', share='lot-g1',
                         interval='st-g1', sl=8)
        self.assertTrue(burned['accepted'], burned)
        share = w.snapshot()['gas_share']['lot-g1']
        self.assertEqual(share['burned'], '8')
        self.assertEqual(share['remaining'], '12')

        # 稳定段以外的燃烧声明走原入口挂待核差异：不扣实物份额、不缩小预约占用，
        # 因而不能“腾出”甲烷额度。
        pending_burn = w.flare('burn', (8, 33), 'burn-g1-pending', share='lot-g1',
                              interval='missing-stable-interval', sl=4)
        self.assertEqual(pending_burn['state'], 'pending')
        self.assertEqual(pending_burn['reasons'], ['outside_stable_interval'])
        state_before_reopen = w.snapshot()
        self.assertEqual(state_before_reopen['gas_share']['lot-g1']['burned'], '8')
        self.assertEqual(state_before_reopen['gas_share']['lot-g1']['remaining'], '12')
        self.assertIn('burn-g1-pending', state_before_reopen.get('flare_difference', {}))

        # 关闭并重开 SQLite：时刻不变，待兑现只剩 12 L 气 = 6 L 甲烷
        w.reopen()
        booking = w.booking('bk-g1')
        self.assertEqual(when(booking['chosen']), when(at_iso(9, 0, date)))
        view = w.quota_view()
        g1 = next(b for b in view['bookings'] if b['id'] == 'bk-g1')
        self.assertEqual(g1['effective_pending_gas_sl'], '12')
        self.assertEqual(g1['pending_methane_sl'], '6')
        self.assertEqual(next(e['methane_sl'] for e in view['occupancy']
                             if e['ref'] == 'booking:bk-g1'), '6')

        # 同一 09:30 候选：另一份气签 4 甲烷恰好 6+4=10 可签；签 5（6+5=11）退回
        try5 = w.book('grp-try5', [member('bk-try5', 'lot-g2a', 5, [(9, 30)], date)],
                      clock=(8, 40), request='try-five')
        self.assertFalse(try5['accepted'])
        self.assertEqual(try5['reasons'], ['booking_group_infeasible'])
        self.assertNotIn('bk-try5', w.snapshot().get('gas_booking', {}))

        sign4 = w.book('grp-g2', [member('bk-g2', 'lot-g2b', 4, [(9, 30)], date)],
                       clock=(8, 41), request='sign-four')
        self.assertTrue(sign4['accepted'], sign4)
        self.assertEqual(sign4['bookings'][0]['methane_sl'], '4')

        # 到 09:00 引用原预约提交剩余 12 L 未燃回执：实际 6 甲烷接替预约占量
        fulfill = w.flare('unburned', (9, 0), 'rcpt-g1-12', share='lot-g1',
                          sl=12, booking='bk-g1')
        self.assertTrue(fulfill['accepted'], fulfill)
        state = w.snapshot()
        self.assertEqual(state['gas_share']['lot-g1']['unburned'], '12')
        self.assertEqual(state['gas_share']['lot-g1']['remaining'], '0')
        self.assertEqual(state['gas_booking']['bk-g1']['status'], 'closed_short')
        self.assertEqual(state['gas_booking']['bk-g1']['fulfilled_sl'], '12')
        self.assertEqual(state['gas_booking']['bk-g1']['short_sl'], '8')
        view = w.quota_view()
        actual_g1 = next(a for a in view['actual_unburned'] if a['receipt'] == 'rcpt-g1-12')
        self.assertEqual(actual_g1['methane_sl'], '6')
        self.assertEqual(view['violations'], [])
        refs = {e['ref']: e['methane_sl'] for e in view['occupancy']}
        self.assertEqual(refs['receipt:rcpt-g1-12'], '6')
        self.assertEqual(refs['booking:bk-g2'], '4')
        self.assertNotIn('booking:bk-g1', refs)

        # 同窗追加 1 升预约：6(实际)+4(在约)+1=11 > 10，仍退回
        add1 = w.book('grp-add1', [member('bk-g3', 'lot-g3', 1, [(9, 0)], date)],
                      clock=(9, 0), request='add-one')
        self.assertFalse(add1['accepted'])
        self.assertEqual(add1['reasons'], ['booking_group_infeasible'])
        self.assertNotIn('bk-g3', w.snapshot().get('gas_booking', {}))

        # 重复交同一实物凭条（新请求身份、同一回执身份）：返回原裁定，不再扣份额/额度
        duplicate = w.s.execute('gas.flare-receipt', {
            'request': 'duplicate-rcpt-g1', 'at': at_iso(9, 0, date),
            'flare': 'F', 'window': 'QW', 'kind': 'unburned', 'share': 'lot-g1',
            'sl': 12, 'booking': 'bk-g1', 'receipt': 'rcpt-g1-12'})
        self.assertEqual(duplicate, fulfill)
        state = w.snapshot()
        self.assertEqual(state['gas_share']['lot-g1']['unburned'], '12')
        self.assertEqual(state['gas_share']['lot-g1']['remaining'], '0')
        self.assertEqual(state['gas_booking']['bk-g1']['fulfilled_sl'], '12')
        view = w.quota_view()
        lot_g1_actual = sum((frac(a['methane_sl']) for a in view['actual_unburned']
                             if a['share'] == 'lot-g1'), Fraction(0))
        self.assertEqual(lot_g1_actual, Fraction(6))

        report = w.audit()
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_windows_sl']['F:QW'],
                         {'extracted': '50', 'burned': '8', 'unburned': '12', 'pending': '30'})

    # ---- 题例 4：补录未约未燃 -> A 冲突留痕、额度不被新约抢走、可撤销重办 ----
    def test_late_unburned_marks_conflict_with_windows_and_preserves_quota(self):
        date = '2043-01-06'
        w = self.wb('late-conflict.sqlite', date=date)
        w.extract('lot-A', 10, 'one', (8, 10))
        w.extract('lot-B', 10, 'one', (8, 11))
        w.extract('lot-C', 10, 'one', (8, 12))
        w.quota(limit='10', clock=(8, 20))

        signed_a = w.book('grp-A', [member('A', 'lot-A', 10, [(9, 30)], date)],
                          clock=(8, 25), request='shift-A-booking')
        self.assertTrue(signed_a['accepted'], signed_a)
        seq_a = signed_a['seq']

        # 补录前的提交截面：A 当时确已签发且可兑现（双截止/审计入口可查）
        before = w.snapshot(seq=seq_a)
        self.assertEqual(before['gas_booking']['A']['status'], 'active')
        self.assertEqual(when(before['gas_booking']['A']['chosen']), when(at_iso(9, 30, date)))
        show = audit.show(w.s.db, 'gas', seq=seq_a, key='A')
        self.assertEqual(show['objects']['gas_booking']['status'], 'active')
        self.assertEqual(when(show['objects']['gas_booking']['chosen']), when(at_iso(9, 30, date)))
        old_view = gas.quota_report(w.s.db, seq=seq_a)['F']
        self.assertEqual(old_view['violations'], [])
        self.assertEqual(next(b for b in old_view['bookings'] if b['id'] == 'A')['status'], 'active')
        self.assertEqual(next(b for b in old_view['bookings'] if b['id'] == 'A')['pending_methane_sl'], '10')

        # 补收另一份气在 09:00 已未燃交接 2 甲烷的具名回执（原入口、原身份检查）
        late = w.flare('unburned', (9, 0), 'rcpt-late-B-2', share='lot-B', sl=2)
        self.assertTrue(late['accepted'], late)

        state = w.snapshot()
        self.assertEqual(state['gas_share']['lot-B']['unburned'], '2')
        a = state['gas_booking']['A']
        self.assertEqual(a['status'], 'conflict')
        self.assertEqual(when(a['chosen']), when(at_iso(9, 30, date)))  # 公布时刻不动
        windows = a['conflict_windows']
        self.assertEqual(len(windows), 1)
        win = windows[0]
        self.assertEqual(when(win['start']), when(at_iso(9, 0, date)))
        self.assertEqual(when(win['end']), when(at_iso(10, 0, date)))
        self.assertEqual(win['load_methane'], '12')
        self.assertEqual(win['limit_methane'], '10')
        self.assertIn('booking:A', win['members'])
        self.assertIn('receipt:rcpt-late-B-2', win['members'])
        view = w.quota_view()
        self.assertEqual(len(view['violations']), 1)
        a_view = next(b for b in view['bookings'] if b['id'] == 'A')
        self.assertEqual(a_view['status'], 'conflict')
        self.assertEqual(a_view['conflict_windows'], windows)

        # 冲突 A 仍占原 10 额度：新预约不能趁冲突抢走窗口容量
        steal = w.book('grp-C-steal', [member('C', 'lot-C', 10, [(9, 15)], date)],
                       clock=(9, 5), request='steal-C')
        self.assertFalse(steal['accepted'])
        self.assertEqual(steal['reasons'], ['booking_group_infeasible'])
        small = w.book('grp-C-small', [member('C2', 'lot-C', 1, [(9, 20)], date)],
                       clock=(9, 6), request='steal-C-small')
        self.assertFalse(small['accepted'])
        self.assertEqual(small['reasons'], ['booking_group_infeasible'])
        self.assertEqual(w.snapshot().get('gas_booking', {}).get('C'), None)

        # 账仍然实物一致；冲突是额度裁定而非实物差异
        report = w.audit()
        self.assertTrue(report['consistent'], report['differences'])

        # 值班员在 09:30 时段到来前撤销冲突 A：保留撤销记录，额度释放，
        # 09:00 实际 2 升仍在账
        cancelled = w.cancel('A', clock=(9, 10), request='cancel-conflict-A')
        self.assertTrue(cancelled['accepted'], cancelled)
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertEqual(w.booking('A')['status'], 'cancelled')
        view_after_cancel = w.quota_view()
        self.assertEqual(view_after_cancel['violations'], [])
        self.assertEqual(next(b for b in view_after_cancel['bookings'] if b['id'] == 'A')['status'],
                         'cancelled')

        # 重新办理：原气份余额仍为 10，A2 改约 11:00 可签（签发时刻早于候选）
        rebook = w.book('grp-A2', [member('A2', 'lot-A', 10, [(11, 0)], date)],
                        clock=(9, 15), request='rebook-A2')
        self.assertTrue(rebook['accepted'], rebook)
        self.assertEqual(when(rebook['bookings'][0]['chosen']), when(at_iso(11, 0, date)))
        # 早窗在实际 2 升之外只剩 8 甲烷：先试签 9（2+9=11）退回且不留预约，
        # 再签 8（2+8=10，恰等上限）成功。
        book9 = w.book('grp-C9', [member('C9', 'lot-C', 9, [(9, 30)], date)],
                       clock=(9, 18), request='book-C9')
        self.assertFalse(book9['accepted'])
        self.assertEqual(book9['reasons'], ['booking_group_infeasible'])
        self.assertNotIn('C9', w.snapshot().get('gas_booking', {}))
        book8 = w.book('grp-C8', [member('C8', 'lot-C', 8, [(9, 30)], date)],
                       clock=(9, 19), request='book-C8')
        self.assertTrue(book8['accepted'], book8)
        self.assertEqual(book8['bookings'][0]['methane_sl'], '8')
        self.assertTrue(w.audit()['consistent'])

        # 命令日志同时保留“先签发 A”和“后补录回执”两份交班证据
        commands = w.s.db.execute('SELECT request, op, result FROM commands ORDER BY seq').fetchall()
        ops = {(r['request'], r['op']): r for r in commands}
        self.assertIn(('shift-A-booking', 'gas.booking-group'), ops)
        self.assertIn(('flare-rcpt-late-B-2', 'gas.flare-receipt'), ops)
        self.assertTrue(json_ok(ops[('flare-rcpt-late-B-2', 'gas.flare-receipt')]['result']))

    # ---- 题例 5：半开窗口精确边界与无额度配置旧账兼容 -----------------------
    def test_half_open_boundary_and_legacy_ledger(self):
        window = __import__('datetime').timedelta(minutes=60)
        d = lambda h, m: datetime.fromisoformat(at_iso(h, m).replace('Z', '+00:00'))
        cap = Fraction(10)
        # 恰隔 60 分钟的两笔（各 10）不挤同一窗口
        self.assertEqual(gas.window_violations([(d(9, 0), Fraction(10), 'X'),
                                               (d(10, 0), Fraction(10), 'Y')], cap, window), [])
        # 差 1 分钟则同窗，15 > 10 超载
        violations = gas.window_violations([(d(9, 0), Fraction(10), 'X'),
                                            (d(9, 59), Fraction(5), 'Y')],
                                           cap, window)
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['load_methane'], '15')
        # 恰好等于上限可入账（严格大于才超载）
        self.assertEqual(gas.window_violations([(d(9, 0), Fraction(6), 'X'),
                                                (d(9, 30), Fraction(4), 'Y')], cap, window), [])

        # 未配置甲烷额度的旧账：原有实抽 + 火炬回执链路照旧，审计一致
        w = self.wb('legacy.sqlite')
        self.assertTrue(w.extract('lot-L', 20, 'half', (8, 10))['accepted'])
        self.assertTrue(w.flare('ignite', (8, 30), 'ig-L')['accepted'])
        self.assertTrue(w.flare('stable', (8, 31), 'st-L')['accepted'])
        burn = w.flare('burn', (8, 32), 'burn-L-8', share='lot-L', interval='st-L', sl=8)
        self.assertTrue(burn['accepted'], burn)
        unburned = w.flare('unburned', (8, 40), 'un-L-12', share='lot-L', sl=12)
        self.assertTrue(unburned['accepted'], unburned)
        report = w.audit()
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['gas_windows_sl']['F:QW'],
                         {'extracted': '20', 'burned': '8', 'unburned': '12', 'pending': '0'})
        self.assertEqual(gas.quota_report(w.s.db), {})
        # 旧账上新增预约动作仍受实物余额与“一份气一条在约”约束（无 cap 模式）
        self.assertTrue(w.extract('lot-L2', 10, 'one', (8, 41))['accepted'])
        legacy_book = w.book('grp-legacy', [member('L1', 'lot-L2', 10, [(9, 0)])],
                             clock=(8, 45), request='legacy-booking')
        self.assertTrue(legacy_book['accepted'], legacy_book)
        again = w.book('grp-legacy-2', [member('L2', 'lot-L2', 1, [(9, 5)])],
                       clock=(8, 46), request='legacy-booking-2')
        self.assertFalse(again['accepted'])
        self.assertEqual(again['reasons'], ['share_booking_exists'])

    # ---- 输入与身份校验 -----------------------------------------------------
    def test_booking_input_guards(self):
        w = self.wb('guards.sqlite')
        w.extract('lot-X', 10, 'one', (8, 10))
        w.quota(limit='10')
        # 候选早于签发时刻（签发 08:30，候选 08:00）
        early = w.book('g-early', [member('E', 'lot-X', 1, [(8, 0)])],
                        clock=(8, 30), request='g-early')
        self.assertFalse(early['accepted'])
        self.assertIn('candidate_before_issue', early['reasons'])
        # 候选晚于签发但早于该份气实抽时刻：补登一份业务时点 08:45 的气，
        # 预约签发业务时刻 08:30、候选 08:40 -> 触发 candidate_before_extraction
        self.assertTrue(w.extract('lot-Y', 10, 'one', (8, 45))['accepted'])
        before_extract = w.book('g-bex', [member('BE', 'lot-Y', 1, [(8, 40)])],
                                clock=(8, 30), request='g-bex')
        self.assertFalse(before_extract['accepted'])
        self.assertIn('candidate_before_extraction', before_extract['reasons'])
        # 约走超过余额
        over = w.book('g-over', [member('O', 'lot-X', 11, [(9, 0)])],
                      clock=(8, 30), request='g-over')
        self.assertFalse(over['accepted'])
        self.assertIn('booking_balance_exceeded', over['reasons'])
        # 未知气份 / 错火炬
        wrong = w.book('g-wrong', [{'id': 'W', 'share': 'nope', 'sl': 1,
                                    'candidates': [at_iso(9, 0)]}],
                       clock=(8, 30), request='g-wrong')
        self.assertFalse(wrong['accepted'])
        self.assertEqual(wrong['reasons'], ['unknown_entity'])
        # 同一组内两份请求争同一份气 -> 整组退回
        dup_share = w.book('g-dupshare', [
            member('D1', 'lot-X', 1, [(9, 0)]),
            member('D2', 'lot-X', 1, [(9, 5)])], clock=(8, 30), request='g-dupshare')
        self.assertFalse(dup_share['accepted'])
        self.assertEqual(dup_share['reasons'], ['share_booking_exists'])
        self.assertEqual(w.snapshot().get('gas_booking', {}), {})


def json_ok(text):
    import json
    payload = json.loads(text)
    return payload.get('accepted') is True


if __name__ == '__main__':
    unittest.main(verbosity=2)
