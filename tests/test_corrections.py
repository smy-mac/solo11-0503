"""雨段报高、水已泵入调蓄池后的成组更正回归。

用例全部在 ``TemporaryDirectory`` 下的临时 SQLite 台账上，经生产入口
（``Store.execute('liquid.correct-sign' / 'liquid.correct-post' ...)`` 与
既有 ``liquid.dispatch/load/reconcile``）重放夜班两池账：

* P 池有雨段 R 4L、S 2L，Q 池有 R 4L；R 应减 4（见证上限 P/Q 各 4），
  S 应减 2（只能 P）；
* P 原有一张未装 4L（或 2L）的有效车单，Q 无车单；
* 整单签认的全局安排必须避开“逐段贪心先扣 P 2 再补 Q”的陷阱；
* Q 见证上限只有 3 时整单退回且不留占量，P 原车照常装足；
* 默认弹性做法下，签认后重开数据库仍可给 Q 派 2L 新车并实装 R2，
  P 原车装 R2，过账后 P、Q 皆零；固定分配做法下 Q 新车被拒；
* 签认后证据替换使 R 应减 4→3，旧单整张失效、占量释放、装车不动，
  旧回执过账被拒，可按当前差额重新签认；
* 过账成功后同一回执重送取回原结果，不二次冲减；
* audit 在签认/装车/过账各时点的来源余额与原车单可核对，签认不动库存，
  过账不改写先前装车分录。
"""
import contextlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from landfill_ops import audit
from landfill_ops.__main__ import main as cli_main
from landfill_ops.store import Store, q

T_CFG = '2043-02-01T00:01:00Z'
T_CELL = '2043-02-01T00:02:00Z'
SHIFT_START = '2043-02-01T00:00:00Z'
SHIFT_END = '2043-02-01T00:10:00Z'
SEG_START = '2043-02-01T00:02:00Z'
SEG_END = '2043-02-01T00:08:00Z'
P_WINDOW = ('2043-02-01T01:00:00Z', '2043-02-01T04:00:00Z')
Q_WINDOW = ('2043-02-01T02:00:00Z', '2043-02-01T05:00:00Z')

CAPS_BOTH = [{'rain': 'R', 'witness': 'w-R', 'caps': {'P': 4, 'Q': 4}},
             {'rain': 'S', 'witness': 'w-S', 'caps': {'P': 2}}]


class CorrectionReplay(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.s = Store(self.path)
        self.s.init()
        self._store_open = True
        self.addCleanup(self.close_store)
        self.n = 0

    def close_store(self):
        if self._store_open:
            self._store_open = False
            self.s.db.close()

    def reopen(self):
        self.close_store()
        self.s = Store(self.path)
        self.s.init()
        self._store_open = True

    def call(self, op, at, receipt=None, **data):
        self.n += 1
        payload = {'request': f'req-{self.n}', 'at': at, **data}
        if receipt is not None:
            payload['receipt'] = receipt
        return self.s.execute(op, payload)

    def raw(self, op, payload):
        return self.s.execute(op, payload)

    def state(self):
        return audit.snapshot(self.s.db)

    def report(self, seq=None):
        return audit.audit(self.s.db, seq=seq)

    def nlots(self, pool):
        """池内非零来源 lot（台账会保留余额为 0 的 lot 键）。"""
        lots = self.state()['position'][f'pool:{pool}'].get('lots', {})
        return {origin: value for origin, value in lots.items() if q(value) > 0}

    def liters(self, key):
        return self.report()['liquid_liters'].get(key)

    def assertAuditConsistent(self):
        report = audit.audit(self.s.db)
        self.assertTrue(report['consistent'], report['differences'])
        return report

    # -- 两池账生产夹具 -----------------------------------------------------

    def build_world(self, p_trip_liters=4):
        self.call('liquid.configure', T_CFG, wells={
            'WR': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 1000,
                   'recover_mm': 900, 'tolerance_mm': 0, 'drain_ok': True},
            'WS': {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 1000,
                   'recover_mm': 900, 'tolerance_mm': 0, 'drain_ok': True}},
            pools={'P': {'category': 'raw', 'capacity': 100},
                   'Q': {'category': 'raw', 'capacity': 100}},
            pumps=['pR', 'pS'],
            trucks={'TP': {'category': 'raw', 'capacity': 40},
                    'TQ': {'category': 'raw', 'capacity': 40}},
            facilities={'F': {'category': 'raw', 'qualified': True}})
        self.call('cell.configure', T_CELL, units={'U': {'capacity': 300, 'categories': ['raw']}},
                 faces={
                     'FR': {'unit': 'U', 'well': 'WR', 'area': 1, 'capacity': 100, 'base_mm': 0,
                            'channels': ['cR'], 'exclusive': ['zR'],
                            'coefficients': {'bare': 1, 'covered': '0.2', 'damaged': '0.8'}},
                     'FS': {'unit': 'U', 'well': 'WS', 'area': 1, 'capacity': 100, 'base_mm': 0,
                            'channels': ['cS'], 'exclusive': ['zS'],
                            'coefficients': {'bare': 1, 'covered': '0.2', 'damaged': '0.8'}}})
        # 初报：R 8L、S 2L 进入各自井，随后全部泵入调蓄池形成目标两池账。
        self.call('liquid.accrue', '2043-02-01T00:11:00Z', face='FR', shift='SR',
                 start=SHIFT_START, end=SHIFT_END, production_per_kg=0,
                 rain=[{'id': 'R', 'start': SEG_START, 'end': SEG_END, 'mm': 8}])
        self.call('liquid.accrue', '2043-02-01T00:12:00Z', face='FS', shift='SS',
                 start=SHIFT_START, end=SHIFT_END, production_per_kg=0,
                 rain=[{'id': 'S', 'start': SEG_START, 'end': SEG_END, 'mm': 2}])
        self.call('liquid.pump-plan', '2043-02-01T00:20:00Z', id='plan-RP', pump='pR',
                 well='WR', pool='P', liters=4)
        self.call('liquid.pump', '2043-02-01T00:21:00Z', receipt='pump-RP',
                 plan='plan-RP', generation=1, liters=4)
        self.call('liquid.pump-plan', '2043-02-01T00:22:00Z', id='plan-RQ', pump='pR',
                 well='WR', pool='Q', liters=4)
        self.call('liquid.pump', '2043-02-01T00:23:00Z', receipt='pump-RQ',
                 plan='plan-RQ', generation=1, liters=4)
        self.call('liquid.pump-plan', '2043-02-01T00:24:00Z', id='plan-SP', pump='pS',
                 well='WS', pool='P', liters=2)
        self.call('liquid.pump', '2043-02-01T00:25:00Z', receipt='pump-SP',
                 plan='plan-SP', generation=1, liters=2)
        self.assertEqual(self.nlots('P'), {'rain:R': '4', 'rain:S': '2'})
        self.assertEqual(self.nlots('Q'), {'rain:R': '4'})
        # P 原有有效车单（未装量由参数决定），Q 无车单。
        self.call('liquid.dispatch', '2043-02-01T01:05:00Z', id='trip-P', pool='P',
                 truck='TP', facility='F', liters=p_trip_liters,
                 start=P_WINDOW[0], end=P_WINDOW[1])
        # 夜班复核：覆盖证据重算/改读，R 应为 4（减 4），S 应为 0（减 2）。
        ev_r = self.state()['rain']['R']['evidence']
        ev_s = self.state()['rain']['S']['evidence']
        self.call('liquid.accrue', '2043-02-01T02:00:00Z', face='FR', shift='SR',
                 start=SHIFT_START, end=SHIFT_END, production_per_kg=0,
                 rain=[{'id': 'R', 'start': SEG_START, 'end': SEG_END, 'mm': 4,
                        'replaces': ev_r}])
        self.call('liquid.accrue', '2043-02-01T02:01:00Z', face='FS', shift='SS',
                 start=SHIFT_START, end=SHIFT_END, production_per_kg=0,
                 rain=[{'id': 'S', 'start': SEG_START, 'end': SEG_END, 'mm': 0,
                        'replaces': ev_s}])
        diffs = self.state()['rain_difference']
        self.assertEqual((diffs['R']['credited'], diffs['R']['revised'], diffs['R']['state']),
                         ('8', '4', 'pending'))
        self.assertEqual((diffs['S']['credited'], diffs['S']['revised'], diffs['S']['state']),
                         ('2', '0', 'pending'))

    def sign(self, sheet_id='CS1', at='2043-02-01T02:10:00Z', lines=None, **extra):
        return self.call('liquid.correct-sign', at, id=sheet_id,
                         lines=CAPS_BOTH if lines is None else lines, **extra)

    def post(self, sheet_id='CS1', at='2043-02-01T02:40:00Z', receipt='post-CS1-r'):
        payload = {'request': f'post-{sheet_id}-req', 'at': at,
                   'receipt': receipt, 'id': sheet_id}
        return self.raw('liquid.correct-post', payload), payload

    # -- 情形一：全局成组安排签下，P 原车保住 R 4L ---------------------------

    def test_baseline_sheet_signs_with_global_plan_and_reserves_p_truck(self):
        self.build_world(p_trip_liters=4)
        before = self.report()['liquid_liters']
        sign = self.sign('CS-A')
        self.assertTrue(sign['accepted'], sign)
        self.assertEqual(sign['state'], 'signed')
        # 唯一可行整单安排：S←P2，P 原车←P-R4，R 差额←Q-R4。
        plan = {(e['rain'], e['pool']): e['liters'] for e in sign['plan']}
        self.assertEqual(plan, {('R', 'Q'): '4', ('S', 'P'): '2'})
        reservations = sign['trip_reservations']
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0], {'trip': 'trip-P', 'pool': 'P',
                                           'unloaded': '4', 'sources': {'rain:R': '4'}})
        # 签认不搬水：各时点来源余额不变，签认命令没有任何分录。
        sign_seq = sign['seq']
        self.assertEqual(self.report(seq=sign_seq)['liquid_liters'], before)
        self.assertEqual([p for p in self.report(seq=sign_seq)['postings']
                          if p['seq'] == sign_seq], [])
        self.assertIsNone(self.state()['position'].get('correction:raw'))
        self.assertEqual(self.nlots('P'), {'rain:R': '4', 'rain:S': '2'})
        self.assertEqual(self.nlots('Q'), {'rain:R': '4'})
        # 查询可见（与 CLI ``liquid show --id CS-A`` 同一路径）：扣量位置均为
        # “暂定、可调整”。
        shown = audit.show(self.s.db, 'liquid', key='CS-A')['objects']['correction_sheet']
        self.assertEqual(shown['id'], 'CS-A')
        self.assertEqual(shown['state'], 'signed')
        self.assertTrue(shown['plan'])
        self.assertTrue(all(e['state'] == 'planned' and e['adjustable'] for e in shown['plan']))

        # 按签认时保全的来源兑现 P 原车 4L：实装走真实池到车分录，取 R 而非 S。
        load = self.call('liquid.load', '2043-02-01T02:20:00Z', receipt='load-P-A',
                         trip='trip-P', liters=4)
        self.assertTrue(load['accepted'], load)
        self.assertEqual(self.state()['position']['truck:TP']['lots'], {'rain:R': '4'})
        self.assertEqual(self.nlots('P'), {'rain:S': '2'})
        self.assertEqual(self.state()['trip']['trip-P']['remaining'], '0')
        # 持单独立回执一次过账：R4 全部由 Q 出，S2 由 P 出，两池结清。
        posted, _ = self.post('CS-A', at='2043-02-01T02:40:00Z', receipt='post-CS-A-r')
        self.assertTrue(posted['accepted'], posted)
        self.assertEqual({(e['rain'], e['pool']): e['liters'] for e in posted['posted_edges']},
                         {('R', 'Q'): '4', ('S', 'P'): '2'})
        self.assertEqual(self.liters('pool:P'), '0')
        self.assertEqual(self.liters('pool:Q'), '0')
        self.assertEqual(self.liters('correction:raw'), '6')
        self.assertEqual(self.report()['liquid_origins']['correction:raw'],
                         {'rain:R': '4', 'rain:S': '2'})
        self.assertAuditConsistent()

    # -- 情形二：Q 见证上限 3 → 整张退回、不留占量、P 原车照常装足 ----------

    def test_witness_cap_shortfall_returns_whole_sheet_and_truck_loads(self):
        self.build_world(p_trip_liters=4)
        bad = self.call('liquid.correct-sign', '2043-02-01T02:10:00Z', id='CS-BAD', lines=[
            {'rain': 'R', 'witness': 'w-R', 'caps': {'P': 4, 'Q': 3}},
            {'rain': 'S', 'witness': 'w-S', 'caps': {'P': 2}}])
        self.assertFalse(bad['accepted'])
        self.assertIn('correction_arrangement_unfeasible', bad['reasons'])
        self.assertEqual(self.state().get('correction_sheet', {}), {})
        # 拒绝的更正单没有留下任何占量：P 原车走原装车入口装 4L，按 lot 顺序取 R。
        load = self.call('liquid.load', '2043-02-01T02:20:00Z', receipt='load-P-after-reject',
                        trip='trip-P', liters=4)
        self.assertTrue(load['accepted'], load)
        self.assertEqual(self.nlots('P'), {'rain:S': '2'})
        self.assertEqual(self.state()['position']['truck:TP']['lots'], {'rain:R': '4'})
        trip = self.state()['trip']['trip-P']
        self.assertEqual((trip['remaining'], trip['loaded']), ('0', '4'))
        self.assertAuditConsistent()
        # 按合规上限重新签认并过账，整账结清。
        ok = self.sign('CS-OK', at='2043-02-01T02:30:00Z')
        self.assertTrue(ok['accepted'], ok)
        posted, _ = self.post('CS-OK', at='2043-02-01T02:40:00Z', receipt='post-OK')
        self.assertTrue(posted['accepted'], posted)
        self.assertEqual(self.liters('pool:P'), '0')
        self.assertEqual(self.liters('pool:Q'), '0')
        self.assertEqual(self.liters('correction:raw'), '6')
        self.assertAuditConsistent()

    # -- 情形三（默认弹性做法）：重开后 Q 新车可派可装，全局重排后过账归零 ---

    def test_flex_default_reopened_db_q_new_trip_then_both_trucks_and_post(self):
        self.build_world(p_trip_liters=2)
        sign = self.sign('CS1')
        self.assertTrue(sign['accepted'], sign)
        sign_seq = sign['seq']
        pre_sign_balances = self.report(seq=sign_seq - 1)['liquid_liters']
        self.assertEqual(self.report(seq=sign_seq)['liquid_liters'], pre_sign_balances)

        # 用签认后重开的数据库检验决定。
        self.reopen()
        qd = self.call('liquid.dispatch', '2043-02-01T02:20:00Z', id='trip-Q', pool='Q',
                      truck='TQ', facility='F', liters=2, start=Q_WINDOW[0], end=Q_WINDOW[1])
        self.assertTrue(qd['accepted'], qd)  # 弹性担保：R 仍可 P/Q 各 2 完成
        self.assertIn('trip-Q', self.state()['trip'])

        lq = self.call('liquid.load', '2043-02-01T02:25:00Z', receipt='load-Q-1',
                      trip='trip-Q', liters=2)
        self.assertTrue(lq['accepted'], lq)
        lp = self.call('liquid.load', '2043-02-01T02:30:00Z', receipt='load-P-1',
                      trip='trip-P', liters=2)
        self.assertTrue(lp['accepted'], lp)

        # 两台车各装出 R 的 2L；P 的 S 2L 原样留给冲减，未被 FIFO 顺序吃掉。
        self.assertEqual(self.state()['position']['truck:TQ']['lots'], {'rain:R': '2'})
        self.assertEqual(self.state()['position']['truck:TP']['lots'], {'rain:R': '2'})
        self.assertEqual(self.nlots('P'), {'rain:R': '2', 'rain:S': '2'})
        self.assertEqual(self.nlots('Q'), {'rain:R': '2'})
        for tid in ('trip-P', 'trip-Q'):
            trip = self.state()['trip'][tid]
            self.assertEqual((trip['remaining'], trip['loaded']), ('0', '2'))

        # 过账前截止审计锁定当时来源余额与装车分录：
        # P 已装走 R2，仍剩 R2（待冲减）+ S2（待冲减）共 4L；Q 剩 R2。
        before_post = self.report()  # 过账命令尚未提交
        self.assertEqual(before_post['liquid_liters']['pool:P'], '4')
        self.assertEqual(before_post['liquid_liters']['pool:Q'], '2')
        self.assertEqual(before_post['liquid_liters']['truck:TP'], '2')
        self.assertEqual(before_post['liquid_liters']['truck:TQ'], '2')

        posted, payload = self.post('CS1')
        self.assertTrue(posted['accepted'], posted)
        self.assertEqual(posted['state'], 'posted')
        edges = {(e['rain'], e['pool']): e['liters'] for e in posted['posted_edges']}
        self.assertEqual(edges, {('R', 'P'): '2', ('R', 'Q'): '2', ('S', 'P'): '2'})
        self.assertEqual(self.liters('pool:P'), '0')
        self.assertEqual(self.liters('pool:Q'), '0')
        self.assertEqual(self.liters('correction:raw'), '6')
        self.assertEqual(self.report()['liquid_origins']['correction:raw'],
                         {'rain:R': '4', 'rain:S': '2'})

        sheet = self.state()['correction_sheet']['CS1']
        self.assertEqual(sheet['state'], 'posted')
        self.assertEqual({(e['rain'], e['pool']) for e in sheet['posted_edges']},
                         {('R', 'P'), ('R', 'Q'), ('S', 'P')})
        self.assertTrue(all(e['state'] == 'posted' for e in sheet['posted_edges']))
        self.assertAuditConsistent()

        # 装车分录是真实池到车分录，过账没有改写它们。
        load_rows = [p for p in self.report()['postings']
                     if p['target'].startswith('truck:') and p['origin'] == 'rain:R']
        self.assertEqual({(p['source'], p['target'], p['liters']) for p in load_rows},
                         {('pool:Q', 'truck:TQ', '2'), ('pool:P', 'truck:TP', '2')})

        # 重开后重送同一回执（同一请求）→ 取回原结果，不二次冲减。
        self.reopen()
        again = self.raw('liquid.correct-post', dict(payload))
        self.assertEqual(again['seq'], posted['seq'])
        self.assertEqual(again['posted_edges'], posted['posted_edges'])
        self.assertEqual(self.liters('correction:raw'), '6')
        # 同一独立回执换请求重送，仍由回执去重取回原裁定。
        again_receipt = self.raw('liquid.correct-post',
                                 {**payload, 'request': 'post-CS1-req-alias'})
        self.assertEqual(again_receipt['seq'], posted['seq'])
        self.assertEqual(self.liters('correction:raw'), '6')
        self.assertAuditConsistent()

    # -- 情形三对照：显式固定 Q 承担 R4，Q 新车被拒，结局为 P 剩 R2 ---------

    def test_fixed_allocation_locks_q_and_rejects_new_q_trip(self):
        self.build_world(p_trip_liters=2)
        sign = self.sign('CS-FIX', allocation_mode='fixed', allocations=[
            {'rain': 'R', 'pool': 'Q', 'liters': '4'},
            {'rain': 'S', 'pool': 'P', 'liters': '2'}])
        self.assertTrue(sign['accepted'], sign)
        sheet = self.state()['correction_sheet']['CS-FIX']
        self.assertEqual(sheet['allocation_mode'], 'fixed')
        self.assertEqual([(e['rain'], e['pool'], e['liters']) for e in sheet['plan']],
                         [('R', 'Q', '4'), ('S', 'P', '2')])
        self.assertTrue(all(e['state'] == 'fixed' and not e['adjustable'] for e in sheet['plan']))

        qd = self.call('liquid.dispatch', '2043-02-01T02:20:00Z', id='trip-Q', pool='Q',
                      truck='TQ', facility='F', liters=2, start=Q_WINDOW[0], end=Q_WINDOW[1])
        self.assertFalse(qd['accepted'])
        self.assertIn('correction_arrangement_unfeasible', qd['reasons'])
        self.assertNotIn('trip-Q', self.state()['trip'])  # 拒绝不留车单

        lp = self.call('liquid.load', '2043-02-01T02:30:00Z', receipt='load-P-fix',
                      trip='trip-P', liters=2)
        self.assertTrue(lp['accepted'], lp)
        # P 原车必须装足且取 R；已锁定给更正的 S2 不动。
        self.assertEqual(self.state()['position']['truck:TP']['lots'], {'rain:R': '2'})
        self.assertEqual(self.nlots('P'), {'rain:R': '2', 'rain:S': '2'})

        posted, _ = self.post('CS-FIX', receipt='post-fix-r')
        self.assertTrue(posted['accepted'], posted)
        self.assertEqual({(e['rain'], e['pool']): e['liters'] for e in posted['posted_edges']},
                         {('R', 'Q'): '4', ('S', 'P'): '2'})
        self.assertEqual(self.liters('pool:P'), '2')
        self.assertEqual(self.nlots('P'), {'rain:R': '2'})  # 原车装走 R2 后余 R2
        self.assertEqual(self.liters('pool:Q'), '0')
        self.assertEqual(self.liters('correction:raw'), '6')
        self.assertAuditConsistent()

    def test_fixed_sign_rejects_unbalanced_or_over_cap_allocations(self):
        self.build_world(p_trip_liters=2)
        bad_sum = self.sign('CS-BAD-SUM', allocation_mode='fixed', allocations=[
            {'rain': 'R', 'pool': 'Q', 'liters': '3'},
            {'rain': 'S', 'pool': 'P', 'liters': '2'}])
        self.assertFalse(bad_sum['accepted'])
        self.assertIn('allocation_sum_mismatch', bad_sum['reasons'])
        bad_cap = self.sign('CS-BAD-CAP', allocation_mode='fixed', allocations=[
            {'rain': 'R', 'pool': 'Q', 'liters': '5'},
            {'rain': 'S', 'pool': 'P', 'liters': '2'}])
        self.assertFalse(bad_cap['accepted'])
        self.assertIn('allocation_exceeds_witness_cap', bad_cap['reasons'])
        self.assertEqual(self.state().get('correction_sheet', {}), {})
        self.assertAuditConsistent()

    # -- 情形四：签认后证据替换改变应减量 → 旧单失效、释放占量、可重签 --------

    def test_evidence_replacement_voids_sheet_with_loading_actuals(self):
        self.build_world(p_trip_liters=4)
        sign = self.sign('CS-E')
        self.assertTrue(sign['accepted'], sign)
        load = self.call('liquid.load', '2043-02-01T02:15:00Z', receipt='load-P-E',
                        trip='trip-P', liters=4)
        self.assertTrue(load['accepted'], load)
        load_seq = load['seq']
        self.assertEqual(self.state()['position']['truck:TP']['lots'], {'rain:R': '4'})

        # 另一份已受理雨段证据替换签认依据：R 应减由 4 改为 3（mm 4→5）。
        ev_current = self.state()['rain']['R']['evidence']
        change = self.call('liquid.accrue', '2043-02-01T03:00:00Z', face='FR', shift='SR',
                          start=SHIFT_START, end=SHIFT_END, production_per_kg=0,
                          rain=[{'id': 'R', 'start': SEG_START, 'end': SEG_END, 'mm': 5,
                                 'replaces': ev_current}])
        self.assertTrue(change['accepted'], change)
        diff = self.state()['rain_difference']['R']
        self.assertEqual((diff['credited'], diff['revised']), ('8', '5'))
        sheet = self.state()['correction_sheet']['CS-E']
        self.assertEqual(sheet['state'], 'void')
        self.assertEqual(sheet['void_reason'], 'rain_evidence_recomputed')

        # 持旧单 + 旧独立回执过账：整张退回，不产生更正分录。
        old_post = self.call('liquid.correct-post', '2043-02-01T03:05:00Z',
                            receipt='post-old-E', id='CS-E')
        self.assertFalse(old_post['accepted'])
        self.assertIn('correction_sheet_void', old_post['reasons'])
        self.assertIsNone(self.state()['position'].get('correction:raw'))

        # 已装车水量与装车分录不动。
        load_rows = [p for p in self.report(seq=change['seq'])['postings']
                     if p['seq'] == load_seq]
        self.assertEqual(len(load_rows), 1)
        self.assertEqual((load_rows[0]['source'], load_rows[0]['target'], load_rows[0]['liters']),
                         ('pool:P', 'truck:TP', '4'))
        self.assertEqual(self.state()['position']['truck:TP']['liters'], '4')
        self.assertEqual(self.nlots('P'), {'rain:S': '2'})
        self.assertEqual(self.nlots('Q'), {'rain:R': '4'})
        self.assertAuditConsistent()

        # 按当前差额（R=3）重新签认并过账。
        resign = self.sign('CS-E2', at='2043-02-01T03:20:00Z',
                           lines=[{'rain': 'R', 'witness': 'w-R3', 'caps': {'P': 4, 'Q': 4}},
                                  {'rain': 'S', 'witness': 'w-S2', 'caps': {'P': 2}}])
        self.assertTrue(resign['accepted'], resign)
        self.assertEqual({(e['rain'], e['pool']): e['liters'] for e in resign['plan']},
                         {('R', 'Q'): '3', ('S', 'P'): '2'})
        posted, _ = self.post('CS-E2', at='2043-02-01T03:25:00Z', receipt='post-E2-r')
        self.assertTrue(posted['accepted'], posted)
        self.assertEqual(self.liters('pool:P'), '0')
        self.assertEqual(self.liters('pool:Q'), '1')  # Q 的 R4 只冲减 3
        self.assertEqual(self.liters('correction:raw'), '5')
        self.assertEqual(self.report()['liquid_origins']['correction:raw'],
                         {'rain:R': '3', 'rain:S': '2'})
        self.assertAuditConsistent()

    # -- 旧 reconcile 入口保留：水已泵走时仍从雨段记录位置扣并留待核 ----------

    def test_legacy_reconcile_entry_preserved_for_pumped_water(self):
        self.build_world(p_trip_liters=4)
        rain = self.state()['rain']['R']
        reply = self.call('liquid.reconcile', '2043-02-01T02:15:00Z', receipt='old-recon-R',
                         rain='R', position='well:WR', witness='old-check',
                         source_evidence=rain['evidence'])
        self.assertFalse(reply['accepted'])
        self.assertIn('insufficient_liquid', reply['reasons'])
        self.assertEqual(self.state()['rain_difference']['R']['state'], 'pending')
        self.assertEqual(self.liters('pool:P'), '6')
        self.assertEqual(self.liters('pool:Q'), '4')
        self.assertAuditConsistent()

    # -- CLI 接线与 JSON 文件入口 -------------------------------------------

    def test_cli_exposes_new_actions_and_post_file(self):
        self.build_world(p_trip_liters=2)
        sign = self.sign('CS1')
        self.assertTrue(sign['accepted'], sign)
        # 先经原装车入口兑现 P 原单 2L，再由 CLI 提交独立回执过账。
        load = self.call('liquid.load', '2043-02-01T02:30:00Z', receipt='load-P-cli',
                         trip='trip-P', liters=2)
        self.assertTrue(load['accepted'], load)
        self.close_store()
        post_file = Path(self.temp.name) / 'post.json'
        post_file.write_text(json.dumps({
            'request': 'cli-post-CS1', 'at': '2043-02-01T02:40:00Z',
            'receipt': 'cli-post-r', 'id': 'CS1'}), encoding='utf-8')
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli_main(['--db', str(self.path), 'liquid', 'correct-post', '--file', str(post_file)])
        self.assertEqual(rc, 0, stdout.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertTrue(result['accepted'], result)
        self.assertEqual(result['state'], 'posted')
        # 仅 P 原车装走过 2L：过账按当时来源求得分摊 R←P2/Q2、S←P2，
        # P 结清，Q 尚余 2L 未被任何车单或更正动用。
        self.assertEqual({(e['rain'], e['pool']): e['liters'] for e in result['posted_edges']},
                         {('R', 'P'): '2', ('R', 'Q'): '2', ('S', 'P'): '2'})
        with Store(self.path) as reopened:
            report = audit.audit(reopened.db)
            self.assertEqual(report['liquid_liters']['pool:P'], '0')
            self.assertEqual(report['liquid_liters']['pool:Q'], '2')
            self.assertEqual(report['liquid_liters']['correction:raw'], '6')
            self.assertTrue(report['consistent'], report['differences'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
