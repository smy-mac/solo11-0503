import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from landfill_ops import audit
from landfill_ops.store import Store


def at(minute):
    return f'2043-06-01T{minute // 60:02}:{minute % 60:02}:00Z'


WELL = {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 1000, 'recover_mm': 900,
        'tolerance_mm': 0, 'drain_ok': True}
COEFFICIENTS = {'bare': '0.5', 'covered': '0.2', 'damaged': '0.9'}


class Backfill(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.store = Store(self.path)
        self.store.init()
        self.addCleanup(lambda: self.store.db.close)

    def reopen(self):
        self.store.db.close()
        self.store = Store(self.path)
        self.store.init()

    def execute(self, op, request, minute, **data):
        reply = self.store.execute(op, {'request': request, 'at': at(minute), **data})
        self.assertTrue(reply['accepted'], reply)
        return reply

    def configure(self, *faces):
        config = self.execute('liquid.configure', 'cfg-liquid', 0,
                              wells={f'W{face}': dict(WELL) for face in faces})
        for index, face in enumerate(faces):
            self.execute('liquid.inspect', f'head-{face}', 1 + index,
                         well=f'W{face}', generation=1, balance_seq=config['seq'], mm=0)
        self.execute('cell.configure', 'cfg-cell', 5,
                     units={'U': {'capacity': 10000, 'categories': ['domestic']}},
                     faces={face: {'unit': 'U', 'well': f'W{face}', 'area': 10, 'capacity': 1000,
                                   'base_mm': 0, 'channels': [f'lane-{face}'],
                                   'coefficients': dict(COEFFICIENTS)} for face in faces})
        minute = 6
        for face in faces:
            self.execute('cell.inspect', f'liner-{face}', minute, face=face, scope='liner', ok=True)
            self.execute('cell.inspect', f'drain-{face}', minute + 1, face=face, scope='drain',
                         well=f'W{face}', ok=True)
            self.execute('cell.activate', f'active-{face}', minute + 2, face=face)
            minute += 3

    def compact(self, face, tag, batch, layer, mass, loose, volume, minute):
        """在 minute 实做一笔压实，卸料与工次依次排在之前。"""
        self.execute('cell.claim', f'claim-un-{tag}', minute - 4, id=f'un-{tag}', face=face,
                     kind='unload', crew='crew', equipment=f'eq-un-{tag}', channels=[f'lane-{face}'],
                     category='domestic', volume=loose)
        self.execute('cell.unload', f'unload-{tag}', minute - 3, receipt=f'unload-{tag}', id=batch,
                     job=f'un-{tag}', face=face, category='domestic', mass=mass, volume=loose)
        self.execute('cell.finish', f'finish-un-{tag}', minute - 2, id=f'un-{tag}')
        self.execute('cell.claim', f'claim-co-{tag}', minute - 1, id=f'co-{tag}', face=face,
                     kind='compact', crew='crew', equipment=f'eq-co-{tag}', channels=[f'lane-{face}'])
        reply = self.execute('cell.compact', f'compact-{tag}', minute, receipt=f'rc-{tag}',
                             job=f'co-{tag}', face=face, batch=batch, layer=layer,
                             mass=mass, loose=loose, volume=volume)
        self.execute('cell.finish', f'finish-co-{tag}', minute + 1, id=f'co-{tag}')
        return reply

    def build_legacy(self):
        """B 面先入两张压实凭证，A 面随后入 2 kg 与 3 kg，再降级为无快账的旧库。"""
        self.configure('A', 'B')
        self.compact('B', 'b1', 'BB1', 'LB', 6, 6, 5, 20)
        self.compact('B', 'b2', 'BB2', 'LB', 4, 4, 3, 26)
        self.compact('A', 'a1', 'BA1', 'LA', 2, 2, 1, 32)
        self.compact('A', 'a2', 'BA2', 'LA', 3, 3, 2, 38)
        self.store.db.execute('DROP TABLE mass_ledger')
        self.store.db.execute('DROP TABLE mass_frontier')
        self.store.db.execute('PRAGMA user_version=2')
        self.reopen()

    def postings(self):
        return audit.audit(self.store.db)['postings']

    def test_late_compaction_at_shift_start_and_resurvey(self):
        self.configure('A')
        self.compact('A', 'a1', 'BA', 'LA', 5, 5, 4, 14)
        first = self.execute('liquid.accrue', 'accrue-s1', 30, face='A', shift='S1',
                             start=at(20), end=at(30), production_per_kg=2)
        self.assertEqual(first['state'], 'accepted')
        self.assertEqual((first['mass'], first['liters']), ('5', '10'))
        self.assertEqual(first['catchup']['processed'], 0)
        report = audit.audit(self.store.db)
        self.assertEqual(report['liquid_liters']['well:WA'], '10')
        self.assertEqual([(p['origin'], p['target'], p['liters']) for p in report['postings']],
                         [('shift:A:S1', 'well:WA', '10')])
        self.reopen()
        self.execute('liquid.inspect', 'head-after-s1', 31, well='WA', generation=1,
                     balance_seq=first['seq'], mm=10)
        # 补交业务时刻恰好等于班初的 4 kg，实物时序合法；复测只改层高
        self.compact('A', 'a2', 'BB', 'LA', 4, 4, 3, 20)
        self.execute('cell.survey', 'survey-late', 22, receipt='survey-late', face='A',
                     bounds=[{'layer': 'LA', 'bottom': 0, 'top': 800}])
        second = self.execute('liquid.accrue', 'accrue-s2', 40, face='A', shift='S2',
                              start=at(20), end=at(40), production_per_kg=2)
        self.assertEqual((second['mass'], second['liters']), ('9', '18'))
        self.assertEqual(second['catchup']['processed'], 0)
        report = audit.audit(self.store.db)
        self.assertEqual(report['liquid_liters']['well:WA'], '28')
        self.assertIn(('shift:A:S2', 'well:WA', '18'),
                      [(p['origin'], p['target'], p['liters']) for p in report['postings']])
        shifts = audit.snapshot(self.store.db)['shift']
        self.assertEqual((shifts['A:S1']['mass'], shifts['A:S1']['liters']), ('5', '10'))
        self.assertEqual(shifts['A:S1']['basis_seq'], first['seq'] - 1)
        self.assertEqual(shifts['A:S2']['basis_seq'], second['seq'] - 1)
        # 新请求重办第一班：不追加来水，班次截面不变
        again = self.execute('liquid.accrue', 'accrue-s1-again', 50, face='A', shift='S1',
                             start=at(20), end=at(30), production_per_kg=2)
        self.assertNotIn('mass', again)
        report = audit.audit(self.store.db)
        self.assertEqual(report['liquid_liters']['well:WA'], '28')
        self.assertEqual([p for p in report['postings'] if p['origin'] == 'shift:A:S1'],
                         [p for p in self.postings() if p['origin'] == 'shift:A:S1'])
        shifts = audit.snapshot(self.store.db)['shift']
        self.assertEqual((shifts['A:S1']['mass'], shifts['A:S1']['liters']), ('5', '10'))
        # 同一请求身份重试返回首次裁定
        replay = self.store.execute('liquid.accrue', {'request': 'accrue-s1', 'at': at(30), 'face': 'A',
                                                      'shift': 'S1', 'start': at(20), 'end': at(30),
                                                      'production_per_kg': 2})
        self.assertEqual(replay, first)

    def test_late_compaction_after_shift_start_not_counted(self):
        self.configure('A')
        self.compact('A', 'a1', 'BA', 'LA', 5, 5, 4, 14)
        first = self.execute('liquid.accrue', 'accrue-s1', 30, face='A', shift='S1',
                             start=at(20), end=at(30), production_per_kg=2)
        self.reopen()
        self.execute('liquid.inspect', 'head-after-s1', 31, well='WA', generation=1,
                     balance_seq=first['seq'], mm=10)
        # 同一笔 4 kg 改报在班初之后，第二班仍只认班初截面的 5 kg
        self.compact('A', 'a2', 'BB', 'LA', 4, 4, 3, 21)
        self.execute('cell.survey', 'survey-late', 23, receipt='survey-late', face='A',
                     bounds=[{'layer': 'LA', 'bottom': 0, 'top': 800}])
        second = self.execute('liquid.accrue', 'accrue-s2', 40, face='A', shift='S2',
                              start=at(20), end=at(40), production_per_kg=2)
        self.assertEqual((second['mass'], second['liters']), ('5', '10'))
        self.assertEqual(audit.audit(self.store.db)['liquid_liters']['well:WA'], '20')

    def test_legacy_per_face_quota_closes_target_face(self):
        self.build_legacy()
        reply = self.execute('liquid.accrue', 'accrue-a', 120, face='A', shift='SA',
                             start=at(60), end=at(120), production_per_kg=2, legacy_limit=2)
        self.assertEqual(reply['state'], 'accepted')
        self.assertEqual((reply['mass'], reply['liters']), ('5', '10'))
        self.assertEqual(reply['catchup']['processed'], 2)
        self.assertTrue(reply['catchup']['complete'])
        self.assertEqual(reply['catchup']['horizon'], reply['seq'] - 1)
        report = audit.audit(self.store.db)
        self.assertEqual(report['liquid_liters']['well:WA'], '10')
        self.assertEqual([(p['origin'], p['liters']) for p in report['postings']], [('shift:A:SA', '10')])
        # 只为 A 面证明了旧账完整，B 面两张凭证留待以后处理
        known = {row['receipt'] for row in self.store.db.execute('SELECT receipt FROM mass_ledger')}
        self.assertEqual(known, {'rc-a1', 'rc-a2'})
        frontiers = {row['face']: row['seq'] for row in self.store.db.execute('SELECT * FROM mass_frontier')}
        self.assertEqual(set(frontiers), {'A'})
        seq_a2 = self.store.db.execute(
            "SELECT seq FROM changes WHERE kind='compaction' AND id='rc-a2'").fetchone()['seq']
        self.assertEqual(frontiers['A'], seq_a2)

    def test_legacy_quota_waits_and_resumes_after_reopen(self):
        self.build_legacy()
        rain = [{'id': 'r1', 'start': at(70), 'end': at(80), 'mm': 2}]
        first = self.execute('liquid.accrue', 'accrue-a-1', 120, face='A', shift='SA',
                             start=at(60), end=at(120), production_per_kg=2, legacy_limit=1, rain=rain)
        self.assertEqual(first['state'], 'pending')
        self.assertEqual(first['reasons'], ['legacy_compaction_backlog'])
        self.assertEqual(first['catchup']['processed'], 1)
        self.assertFalse(first['catchup']['complete'])
        # 等待中的请求不生成班次、不记来水、也不先收同单雨段
        state = audit.snapshot(self.store.db)
        self.assertNotIn('A:SA', state.get('shift', {}))
        self.assertNotIn('r1', state.get('rain', {}))
        self.assertEqual(self.postings(), [])
        # 已完成的补录进度留库，同一请求重试只返回原裁定
        seq_a1 = self.store.db.execute(
            "SELECT seq FROM changes WHERE kind='compaction' AND id='rc-a1'").fetchone()['seq']
        frontier = self.store.db.execute("SELECT seq FROM mass_frontier WHERE face='A'").fetchone()['seq']
        self.assertEqual(frontier, seq_a1)
        replay = self.store.execute('liquid.accrue', {'request': 'accrue-a-1', 'at': at(120), 'face': 'A',
                                                      'shift': 'SA', 'start': at(60), 'end': at(120),
                                                      'production_per_kg': 2, 'legacy_limit': 1, 'rain': rain})
        self.assertEqual(replay, first)
        self.reopen()
        second = self.execute('liquid.accrue', 'accrue-a-2', 120, face='A', shift='SA',
                              start=at(60), end=at(120), production_per_kg=2, legacy_limit=1, rain=rain)
        self.assertEqual(second['state'], 'accepted')
        self.assertEqual(second['catchup']['processed'], 1)
        self.assertEqual((second['mass'], second['liters']), ('5', '10'))
        report = audit.audit(self.store.db)
        self.assertEqual(report['liquid_liters']['well:WA'], '20')
        origins = {(p['origin'], p['liters']) for p in report['postings']}
        self.assertEqual(origins, {('shift:A:SA', '10'), ('rain:r1', '10')})

    def test_new_compaction_during_catchup_not_double_booked(self):
        self.build_legacy()
        first = self.execute('liquid.accrue', 'accrue-a-1', 120, face='A', shift='SA',
                             start=at(60), end=at(120), production_per_kg=2, legacy_limit=1)
        self.assertEqual(first['state'], 'pending')
        self.assertEqual(first['catchup']['processed'], 1)
        self.assertEqual(self.postings(), [])
        # 推进过程中实做一笔 4 kg 压实：随新回执直接入账，不占旧账额度
        self.compact('A', 'a3', 'BA3', 'LA', 4, 4, 3, 44)
        known = {row['receipt'] for row in self.store.db.execute('SELECT receipt FROM mass_ledger')}
        self.assertEqual(known, {'rc-a1', 'rc-a3'})
        # 被拒的压实不入快账
        self.execute('cell.claim', 'claim-co-bad', 46, id='co-bad', face='A', kind='compact',
                     crew='crew', equipment='eq-co-bad', channels=['lane-A'])
        rejected = self.store.execute('cell.compact', {'request': 'compact-bad', 'receipt': 'rc-bad',
                                                       'at': at(47), 'job': 'co-bad', 'face': 'A',
                                                       'batch': 'BA3', 'layer': 'LA',
                                                       'mass': 1, 'loose': 1, 'volume': 1})
        self.assertFalse(rejected['accepted'])
        self.assertEqual(rejected['reasons'], ['batch_spent'])
        known = {row['receipt'] for row in self.store.db.execute('SELECT receipt FROM mass_ledger')}
        self.assertEqual(known, {'rc-a1', 'rc-a3'})
        self.reopen()
        second = self.execute('liquid.accrue', 'accrue-a-2', 120, face='A', shift='SA',
                              start=at(60), end=at(120), production_per_kg=2, legacy_limit=1)
        self.assertEqual(second['state'], 'accepted')
        self.assertEqual(second['catchup']['processed'], 1)
        # 旧 2 kg + 旧 3 kg + 新 4 kg，补账扫描不因同一凭证重复入账
        self.assertEqual((second['mass'], second['liters']), ('9', '18'))
        self.assertEqual(audit.audit(self.store.db)['liquid_liters']['well:WA'], '18')

    def test_legacy_without_limit_completes_in_one_request(self):
        self.build_legacy()
        reply = self.execute('liquid.accrue', 'accrue-a', 120, face='A', shift='SA',
                             start=at(60), end=at(120), production_per_kg=2)
        self.assertEqual(reply['state'], 'accepted')
        self.assertEqual(reply['catchup']['processed'], 2)
        self.assertEqual((reply['mass'], reply['liters']), ('5', '10'))
        self.assertEqual(audit.audit(self.store.db)['liquid_liters']['well:WA'], '10')


if __name__ == '__main__':
    unittest.main()
