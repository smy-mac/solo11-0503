"""压实施工包回归：签发排序、周转留量、逐道实做与中止。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from landfill_ops import audit, cell
from landfill_ops.store import Store


class PackageCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.stores = []
        self.open()
        self.addCleanup(self.close_all)
        self.index = 0
        self.last = None

    def open(self):
        self.s = Store(self.path)
        self.s.init()
        self.stores.append(self.s)

    def reopen(self):
        self.s.db.close()
        self.open()

    def close_all(self):
        for store in self.stores:
            store.db.close()

    def event(self, op, reason=None, actual=False, **data):
        self.index += 1
        key = f'pkg-{self.index}'
        payload = {'at': f'2043-06-01T{self.index // 60:02}:{self.index % 60:02}:00Z', 'request': key, **data}
        if actual:
            payload.setdefault('receipt', key)
        reply = self.s.execute(op, payload)
        self.assertEqual(reply['accepted'], reason is None, reply)
        if reason:
            self.assertIn(reason, reply['reasons'])
        self.last = key
        return reply

    def configure(self, unit_cap, faces):
        wells = {f'W{f}': {'category': 'raw', 'opening': {'origin': f'open-{f}', 'liters': 0},
                           'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 1000, 'recover_mm': 900,
                           'tolerance_mm': 0, 'drain_ok': True} for f in faces}
        cfg = self.event('liquid.configure', wells=wells)
        self.event('cell.configure',
                   units={'U': {'capacity': unit_cap, 'categories': ['domestic']}},
                   faces={f: {'unit': 'U', 'well': f'W{f}', 'area': 10, 'capacity': cap,
                              'channels': [f'lane-{f}'], 'exclusive': [f'zone-{f}'],
                              'coefficients': {'bare': 1, 'covered': '0.2', 'damaged': '0.8'}}
                          for f, cap in faces.items()})
        for f in faces:
            self.event('liquid.inspect', well=f'W{f}', mm=0, generation=1, balance_seq=cfg['seq'])
            self.event('cell.inspect', face=f, scope='liner', ok=True)
            self.event('cell.inspect', face=f, scope='drain', well=f'W{f}', ok=True)
            self.event('cell.activate', face=f)

    def claim(self, job, face, kind, volume=None):
        data = {'id': job, 'face': face, 'kind': kind, 'crew': 'crew',
                'equipment': f'eq-{job}', 'channels': [f'lane-{face}']}
        if volume is not None:
            data.update(category='domestic', volume=volume)
        return self.event('cell.claim', **data)

    def unload(self, batch, job, face, volume):
        return self.event('cell.unload', id=batch, job=job, face=face, category='domestic',
                          mass=volume, volume=volume, actual=True)

    def finish(self, job, state='finished'):
        return self.event('cell.finish', id=job, state=state)

    def compact_step(self, reason=None, **data):
        return self.event('cell.compact', reason, actual=True, **data)

    def show(self, key):
        return audit.show(self.s.db, 'cell', key=key)['objects']['package']

    def scenario1(self, unit_cap=174, c_layer=False):
        """A 余 6、B 余 3、单元余 7、C 面余 14，A、B 各有裸露顶层。"""
        self.configure(unit_cap, {'A': 60, 'B': 60, 'C': 70})
        self.claim('un-A', 'A', 'unload', 54)
        for batch, vol in (('BA0', 34), ('BA1', 10), ('BA2', 10)):
            self.unload(batch, 'un-A', 'A', vol)
        self.finish('un-A')
        self.claim('co-A', 'A', 'compact')
        self.compact_step(job='co-A', face='A', batch='BA0', layer='LA', loose=34, mass=34, volume=34)
        self.claim('un-B', 'B', 'unload', 57)
        for batch, vol in (('BB0', 37), ('BB1', 10), ('BB2', 10)):
            self.unload(batch, 'un-B', 'B', vol)
        self.finish('un-B')
        self.claim('co-B', 'B', 'compact')
        self.compact_step(job='co-B', face='B', batch='BB0', layer='LB', loose=37, mass=37, volume=37)
        self.claim('un-C', 'C', 'unload', 56)
        if c_layer:
            self.unload('BC0', 'un-C', 'C', 26)
            self.unload('BC1', 'un-C', 'C', 30)
            self.finish('un-C')
            self.claim('co-C0', 'C', 'compact')
            self.compact_step(job='co-C0', face='C', batch='BC0', layer='LC', loose=26, mass=26, volume=26)
            self.finish('co-C0')
        else:
            self.unload('BC', 'un-C', 'C', 56)
            self.finish('un-C')

    def plan_payload(self):
        """申报顺序 A增、B增、A减、B减；A减等 B增，B减等 A增。"""
        return [
            {'id': 'A+', 'face': 'A', 'job': 'co-A', 'batch': 'BA1', 'layer': 'LA',
             'loose': 2, 'mass': 2, 'volume': 8, 'min_volume': 8, 'max_volume': 8},
            {'id': 'B+', 'face': 'B', 'job': 'co-B', 'batch': 'BB1', 'layer': 'LB',
             'loose': 2, 'mass': 2, 'volume': 5, 'min_volume': 5, 'max_volume': 5},
            {'id': 'A-', 'after': ['B+'], 'face': 'A', 'job': 'co-A', 'batch': 'BA2', 'layer': 'LA',
             'loose': 8, 'mass': 8, 'volume': 2, 'min_volume': 2, 'max_volume': 2},
            {'id': 'B-', 'after': ['A+'], 'face': 'B', 'job': 'co-B', 'batch': 'BB2', 'layer': 'LB',
             'loose': 5, 'mass': 5, 'volume': 2, 'min_volume': 2, 'max_volume': 2},
        ]

    def test_issue_selects_unit_saving_order_and_completes_with_c_truck(self):
        self.assertIn('plan', cell.ACTIONS)
        self.assertIn('package', audit.GROUPS['cell'].split())
        self.scenario1()
        reply = self.event('cell.plan', id='PKG-1', steps=self.plan_payload())
        self.assertEqual(reply['state'], 'active')
        # 申报顺序在 B增 处超出单元余容；默认选中少占单元余容的排程
        self.assertEqual(reply['order'], ['B+', 'A-', 'A+', 'B-'])
        self.assertEqual(reply['reserve'], {'faces': {'A': '0', 'B': '3', 'C': '0'}, 'unit': '3'})
        self.event('cell.plan', 'package_active', id='PKG-dup', steps=self.plan_payload())
        self.reopen()
        # 单元留量 3 之外，C 的接车承诺不能再多
        self.event('cell.claim', 'capacity_exceeded', id='un-C-big', face='C', kind='unload', crew='crew',
                   equipment='eq-un-C-big', channels=['lane-C'], category='domestic', volume=5)
        self.claim('un-C2', 'C', 'unload', 3)
        self.unload('BC2', 'un-C2', 'C', 3)
        self.finish('un-C2')
        # 按公布的顺序逐道实做
        self.compact_step(package='PKG-1', step='B+', job='co-B', face='B', batch='BB1', layer='LB',
                          loose=2, mass=2, volume=5)
        pkg = self.show('PKG-1')
        self.assertEqual([row['step'] for row in pkg['done']], ['B+'])
        # 已做步骤之前需要的余容随即释放
        self.assertEqual(pkg['reserve'], {'faces': {'A': '0', 'B': '0', 'C': '0'}, 'unit': '0'})
        self.claim('un-C3', 'C', 'unload', 1)
        self.compact_step(package='PKG-1', step='A-', job='co-A', face='A', batch='BA2', layer='LA',
                          loose=8, mass=8, volume=2)
        pkg = self.show('PKG-1')
        self.assertEqual([row['step'] for row in pkg['done']], ['B+', 'A-'])
        self.assertEqual(pkg['reserve']['faces']['A'], '6')
        self.assertEqual(pkg['reserve']['unit'], '6')
        self.compact_step(package='PKG-1', step='A+', job='co-A', face='A', batch='BA1', layer='LA',
                          loose=2, mass=2, volume=8)
        reply = self.compact_step(package='PKG-1', step='B-', job='co-B', face='B', batch='BB2', layer='LB',
                                  loose=5, mass=5, volume=2)
        self.assertEqual(reply['state'], 'completed')
        pkg = self.show('PKG-1')
        self.assertEqual(pkg['state'], 'completed')
        self.assertEqual(len(pkg['done']), 4)
        self.assertEqual(pkg['reserve']['unit'], '0')
        report = audit.audit(self.s.db)
        self.assertTrue(report['consistent'], report['differences'])

    def test_no_feasible_order_rejects_without_side_effects(self):
        self.scenario1(unit_cap=169)  # 单元余容降为 2，两道可先做的工序都放不下
        before = audit.snapshot(self.s.db)
        self.event('cell.plan', 'no_feasible_order', id='PKG-1', steps=self.plan_payload())
        after = audit.snapshot(self.s.db)
        for kind in ('batch', 'layer', 'job', 'face'):
            self.assertEqual(before[kind], after[kind], kind)
        self.assertNotIn('package', after)
        self.assertEqual(after['job']['co-A']['state'], 'active')
        # 后续接单资格不受退回影响
        small = [dict(step) for step in self.plan_payload() if step['id'] in ('A-', 'B-')]
        for step in small:
            step.pop('after', None)
        reply = self.event('cell.plan', id='PKG-2', steps=small)
        self.assertEqual(reply['order'], ['A-', 'B-'])
        self.assertEqual(reply['reserve']['unit'], '0')

    def test_actual_volume_must_keep_remaining_steps_executable(self):
        self.configure(60, {'D': 60})  # 本面与单元均余 5
        self.claim('un-D', 'D', 'unload', 55)
        for batch, vol in (('BD0', 25), ('B1', 10), ('B2', 10), ('B3', 10)):
            self.unload(batch, 'un-D', 'D', vol)
        self.finish('un-D')
        self.claim('co-D', 'D', 'compact')
        self.compact_step(job='co-D', face='D', batch='BD0', layer='LD', loose=25, mass=25, volume=25)
        steps = [
            {'id': 'S1', 'face': 'D', 'job': 'co-D', 'batch': 'B1', 'layer': 'LD',
             'loose': 2, 'mass': 2, 'volume': 2, 'min_volume': 2, 'max_volume': 2},
            {'id': 'S2', 'after': ['S1'], 'face': 'D', 'job': 'co-D', 'batch': 'B2', 'layer': 'LD',
             'loose': 1, 'mass': 1, 'volume': 3, 'min_volume': 3, 'max_volume': 4},
            {'id': 'S3', 'after': ['S2'], 'face': 'D', 'job': 'co-D', 'batch': 'B3', 'layer': 'LD',
             'loose': 1, 'mass': 1, 'volume': 4, 'min_volume': 4, 'max_volume': 4},
        ]
        reply = self.event('cell.plan', id='PKG-D', steps=steps)
        self.assertEqual(reply['order'], ['S1', 'S2', 'S3'])
        self.assertEqual(reply['reserve'], {'faces': {'D': '5'}, 'unit': '5'})
        # 不按已签顺序、与签发内容不符、超出申报区间都退回
        self.compact_step('step_out_of_order', package='PKG-D', step='S2', job='co-D', face='D',
                          batch='B2', layer='LD', loose=1, mass=1, volume=3)
        self.compact_step('step_mismatch', package='PKG-D', step='S1', job='co-D', face='D',
                          batch='B2', layer='LD', loose=1, mass=1, volume=2)
        self.compact_step('volume_out_of_range', package='PKG-D', step='S1', job='co-D', face='D',
                          batch='B1', layer='LD', loose=2, mass=2, volume=3)
        self.compact_step(package='PKG-D', step='S1', job='co-D', face='D', batch='B1', layer='LD',
                          loose=2, mass=2, volume=2)
        # 第二步报净增 3：当前装得下，但第三步将只剩 2 可用
        reply = self.compact_step('package_step_stranded', package='PKG-D', step='S2', job='co-D', face='D',
                                  batch='B2', layer='LD', loose=1, mass=1, volume=4)
        self.assertEqual(reply['step'], 'S3')
        # 查询仍只有第一步实做，批次、层界和进度未变
        pkg = self.show('PKG-D')
        self.assertEqual([row['step'] for row in pkg['done']], ['S1'])
        state = audit.snapshot(self.s.db)
        self.assertEqual(state['batch']['B2']['loose'], '10')
        self.assertEqual(state['layer']['LD']['top'], '2700')
        self.assertEqual(len(state['compaction']), 2)
        # 按净增 2 重新登记，再完成第三步，恰好用尽余容
        self.compact_step(package='PKG-D', step='S2', job='co-D', face='D', batch='B2', layer='LD',
                          loose=1, mass=1, volume=3)
        self.index += 1
        s3 = {'at': f'2043-06-01T{self.index // 60:02}:{self.index % 60:02}:00Z',
              'request': f'pkg-{self.index}', 'receipt': f'pkg-{self.index}',
              'package': 'PKG-D', 'step': 'S3', 'job': 'co-D', 'face': 'D',
              'batch': 'B3', 'layer': 'LD', 'loose': 1, 'mass': 1, 'volume': 4}
        reply = self.s.execute('cell.compact', s3)
        self.assertTrue(reply['accepted'], reply)
        self.assertEqual(reply['state'], 'completed')
        report = audit.audit(self.s.db)
        self.assertTrue(report['consistent'], report['differences'])
        self.assertEqual(report['faces']['D']['occupied_m3'], '60')
        # 重送已接受的实做回执，取回原结果，不再耗料或推进
        resend = self.s.execute('cell.compact', {**s3, 'request': 'pkg-resend'})
        self.assertEqual(resend, reply)
        state = audit.snapshot(self.s.db)
        self.assertEqual(state['batch']['B3']['loose'], '9')
        self.assertEqual(len(self.show('PKG-D')['done']), 3)

    def test_active_package_suspends_plain_work_and_aborts_on_job_finish(self):
        self.scenario1(c_layer=True)
        self.event('cell.plan', id='PKG-1', steps=self.plan_payload())
        # 有效包期间新增实体覆盖暂缓
        self.claim('cv-C', 'C', 'cover')
        self.event('cell.cover', 'package_active', job='cv-C', face='C', layer='LC',
                   mass=1, volume=1, actual=True)
        self.finish('cv-C', 'cancelled')
        # 普通卸料仍按已有资格及留量办理
        self.claim('un-C2', 'C', 'unload', 3)
        self.finish('un-C2', 'cancelled')
        # 未经该包安排的普通压实暂缓
        self.claim('co-C', 'C', 'compact')
        self.compact_step('package_active', job='co-C', face='C', batch='BC1', layer='LC',
                          loose=5, mass=5, volume=4)
        # 包内工序照常实做
        self.compact_step(package='PKG-1', step='B+', job='co-B', face='B', batch='BB1', layer='LB',
                          loose=2, mass=2, volume=5)
        # 压实工次被结束，剩余步骤无法执行，包中止并释放余下留量
        self.finish('co-B')
        pkg = self.show('PKG-1')
        self.assertEqual(pkg['state'], 'aborted')
        self.assertEqual([row['step'] for row in pkg['done']], ['B+'])
        self.assertEqual(pkg['reserve'], {'faces': {'A': '0', 'B': '0', 'C': '0'}, 'unit': '0'})
        self.assertEqual(pkg['cause'], {'step': 'B-', 'reason': 'wrong_job_scope'})
        # 没有有效包的单元照常办理
        self.compact_step(job='co-C', face='C', batch='BC1', layer='LC', loose=5, mass=5, volume=4)
        self.assertTrue(audit.audit(self.s.db)['consistent'])

    def test_cover_evidence_aborts_package(self):
        self.configure(60, {'E': 60})
        self.claim('un-E', 'E', 'unload', 40)
        for batch, vol in (('BE0', 30), ('BE1', 10)):
            self.unload(batch, 'un-E', 'E', vol)
        self.finish('un-E')
        self.claim('co-E0', 'E', 'compact')
        self.compact_step(job='co-E0', face='E', batch='BE0', layer='LE', loose=30, mass=30, volume=30)
        self.finish('co-E0')
        self.claim('cv-E', 'E', 'cover')
        self.event('cell.cover', job='cv-E', face='E', layer='LE', mass=1, volume=1, actual=True)
        self.finish('cv-E')
        # 覆盖之上续起新裸层，施工包续做该层
        self.claim('co-E', 'E', 'compact')
        self.compact_step(job='co-E', face='E', batch='BE1', layer='LE2', loose=5, mass=5, volume=4)
        self.assertEqual(audit.snapshot(self.s.db)['face']['E']['coverage'], 'bare')
        steps = [{'id': 'T1', 'face': 'E', 'job': 'co-E', 'batch': 'BE1', 'layer': 'LE2',
                  'loose': 2, 'mass': 2, 'volume': 3, 'min_volume': 3, 'max_volume': 3}]
        reply = self.event('cell.plan', id='PKG-E', steps=steps)
        self.assertEqual(reply['state'], 'active')
        # 原入口受理的覆盖证据更正使裸层资格失效，包中止
        cover = audit.snapshot(self.s.db)['coverage']
        leaf = next(key for key, row in cover.items() if not row.get('superseded') and row['state'] == 'covered')
        self.event('cell.cover', face='E', layer='LE', mass=1, volume=1, replaces=leaf, actual=True)
        pkg = self.show('PKG-E')
        self.assertEqual(pkg['state'], 'aborted')
        self.assertEqual(pkg['cause'], {'step': 'T1', 'reason': 'layer_unavailable'})
        self.assertEqual(pkg['reserve']['unit'], '0')
        self.assertTrue(audit.audit(self.s.db)['consistent'])

    def test_plan_validation_rejections(self):
        self.scenario1()
        payload = self.plan_payload()
        self.event('cell.plan', 'too_many_steps', id='P1', steps=payload * 3)
        out_of_range = [dict(payload[0], min_volume=9, max_volume=10)]
        self.event('cell.plan', 'range_invalid', id='P2', steps=out_of_range)
        self.event('cell.plan', 'unknown_predecessor', id='P3', steps=[dict(payload[0], after=['ZZ'])])
        self.claim('un-C9', 'C', 'unload', 1)
        self.event('cell.plan', 'wrong_job_scope', id='P4', steps=[dict(payload[0], job='un-C9')])
        self.assertNotIn('package', audit.snapshot(self.s.db))

    def test_survey_evidence_aborts_package_and_is_kept(self):
        self.scenario1()
        self.event('cell.plan', id='PKG-1', steps=self.plan_payload())
        reply = self.event('cell.survey', face='A', actual=True,
                           bounds=[{'layer': 'LX', 'bottom': 0, 'top': 100}])
        self.assertEqual(reply['state'], 'pending')
        self.assertEqual(reply['reasons'], ['survey_scope_or_bounds'])
        pkg = self.show('PKG-1')
        self.assertEqual(pkg['state'], 'aborted')
        self.assertEqual(pkg['cause'], {'step': 'A-', 'reason': 'geometry_pending'})
        self.assertEqual(pkg['done'], [])
        self.assertEqual(pkg['reserve'], {'faces': {'A': '0', 'B': '0', 'C': '0'}, 'unit': '0'})
        state = audit.snapshot(self.s.db)
        issue = state['face']['A'].get('survey_issue')
        self.assertTrue(issue)
        self.assertEqual(state['evidence'][issue]['scope'], 'survey:A')
        self.assertTrue(audit.audit(self.s.db)['consistent'])


if __name__ == '__main__':
    unittest.main()
