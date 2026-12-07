"""成组复测（测量控制网误差组）的容量、气井与补测收窄测试。

包含两类用例：

* 进程内 SQLite 台账上的完整交班链路（含关闭后重开），精确核对裁定与余额；
* 经现有命令入口 ``python3 -B -m landfill_ops`` 子进程演练的脚本
  ``scripts/group_handover_drill.py``（每次命令都是新进程、重开数据库）。
"""
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from landfill_ops import audit
from landfill_ops.store import Store

ROOT = Path(__file__).resolve().parents[1]

GROUP_PAYLOAD = {
    'id': 'GS-AB',
    'errors': {'x': {'low': '-200', 'high': '200'}, 'y': {'low': '-200', 'high': '200'}},
    'constraints': [{'a': 'x', 'b': 'y', 'delta': '0'}],
    'bounds': [
        {'face': 'A', 'layers': [{'layer': 'LA', 'bottom': '0',
                                  'top': {'base': '1000', 'error': 'x', 'sign': 1}}]},
        {'face': 'B', 'layers': [{'layer': 'LB', 'bottom': '0',
                                  'top': {'base': '1000', 'error': 'y', 'sign': -1}}]},
    ],
}


class GroupScenario(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.s = Store(self.path)
        self.s.init()
        self.addCleanup(lambda: self.s.db.close())
        self.when = datetime(2044, 1, 1, tzinfo=timezone.utc)
        self.n = 0

    def call(self, op, data, accepted=True, reason=None):
        self.n += 1
        self.when += timedelta(minutes=1)
        at = self.when.isoformat(timespec='seconds').replace('+00:00', 'Z')
        reply = self.s.execute(op, {'request': f'g-{self.n:03d}-{op.replace(".", "-")}',
                                    'at': at, **data})
        self.assertEqual(reply['accepted'], accepted, reply)
        if reason is not None:
            self.assertIn(reason, reply['reasons'], reply)
        return reply

    def reopen(self):
        self.s.db.close()
        self.s = Store(self.path)
        self.s.init()
        return self.s

    def state(self, store=None):
        return audit.snapshot((store or self.s).db)

    def report(self, store=None):
        report = audit.audit((store or self.s).db)
        self.assertTrue(report['consistent'], report['differences'])
        return report

    def build_base(self):
        lr = self.call('liquid.configure', {'wells': {
            w: {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1, 'limit_mm': 80,
                'recover_mm': 60, 'tolerance_mm': 0, 'drain_ok': True}
            for w in ('WA', 'WB', 'WC')}})
        lseq = lr['seq']
        self.call('cell.configure', {'units': {'U': {'capacity': '3', 'categories': ['domestic']}},
                                     'faces': {
            'A': {'unit': 'U', 'well': 'WA', 'area': '1', 'capacity': '2', 'base_mm': '0',
                  'channels': ['lane-A'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}},
            'B': {'unit': 'U', 'well': 'WB', 'area': '1', 'capacity': '2', 'base_mm': '0',
                  'channels': ['lane-B'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}},
            'C': {'unit': 'U', 'well': 'WC', 'area': '1', 'capacity': '1', 'base_mm': '0',
                  'channels': ['lane-C'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}}}})
        for face, well, lane in (('A', 'WA', 'lane-A'), ('B', 'WB', 'lane-B'), ('C', 'WC', 'lane-C')):
            self.call('cell.inspect', {'face': face, 'scope': 'liner', 'ok': True})
            self.call('cell.inspect', {'face': face, 'scope': 'drain', 'well': well, 'ok': True})
            self.call('liquid.inspect', {'well': well, 'mm': '0', 'generation': 1,
                                          'balance_seq': lseq})
            self.call('cell.activate', {'face': face})
        for face, lane, layer in (('A', 'lane-A', 'LA'), ('B', 'lane-B', 'LB')):
            self.call('cell.claim', {'id': f'job-setup-{face}', 'face': face, 'kind': 'unload',
                                      'crew': 'crew', 'equipment': f'truck-{face}', 'channels': [lane],
                                      'category': 'domestic', 'volume': '1'})
            self.call('cell.unload', {'id': f'batch-setup-{face}', 'job': f'job-setup-{face}',
                                      'face': face, 'category': 'domestic', 'mass': '1000', 'volume': '1',
                                      'receipt': f'rcpt-batch-{face}'})
            self.call('cell.finish', {'id': f'job-setup-{face}', 'state': 'finished'})
            self.call('cell.claim', {'id': f'cjob-setup-{face}', 'face': face, 'kind': 'compact',
                                     'crew': 'crew', 'equipment': f'machine-{face}', 'channels': [lane]})
            self.call('cell.compact', {'job': f'cjob-setup-{face}', 'face': face,
                                       'batch': f'batch-setup-{face}', 'layer': layer,
                                       'mass': '1000', 'loose': '1', 'volume': '1',
                                       'receipt': f'rcpt-compact-{face}'})
            self.call('cell.finish', {'id': f'cjob-setup-{face}', 'state': 'finished'})
        self.call('gas.configure', {
            'flares': {'F': {'capacity': '100'}},
            'branches': {'BJ': {'flare': 'F', 'capacity': '10'}},
            'existing_layers': {'LH': {'bottom': '0', 'top': '2000', 'basis': 'outside'}},
            'wells': {
                'G': {'layer': 'LA', 'branch': 'BJ', 'sump': 'WA', 'margin_mm': '0',
                      'oxygen_limit': '0.02', 'oxygen_stop': '0.05', 'liquid_stop': '20',
                      'vacuum_min': '1', 'vacuum_max': '100', 'max_sl': '10', 'limited_sl': '5'},
                'H': {'layer': 'LH', 'branch': 'BJ', 'sump': 'WC', 'margin_mm': '0',
                      'oxygen_limit': '0.02', 'oxygen_stop': '0.05', 'liquid_stop': '20',
                      'vacuum_min': '1', 'vacuum_max': '100', 'max_sl': '10', 'limited_sl': '5'}}})
        obs = {'layer': 'LA', 'geometry': 1, 'repair_generation': 0, 'mouth_mm': '2000',
               'depth_mm': '2000', 'screen_low': '850', 'screen_high': '950', 'vacuum_pa': '10',
               'methane': '0.5', 'oxygen': '0.01', 'other': '0.49', 'liquid_mm': '0'}
        self.call('gas.observe', {'well': 'G', **obs})
        self.call('gas.observe', {'well': 'H', **{**obs, 'layer': 'LH',
                                                  'screen_low': '100', 'screen_high': '1900'}})
        self.call('gas.group', {'id': 'grant-G', 'window': 'W1', 'requests': {'G': '10'}})
        self.call('gas.extract', {'well': 'G', 'group': 'grant-G', 'window': 'W1', 'sl': '4',
                                  'liquid_mm': '0', 'condensate_liters': '0', 'methane': '0.5',
                                  'oxygen': '0.01', 'other': '0.49', 'receipt': 'share-G-4'})


class TestGroupCapacityAndKeepOccupation(GroupScenario):
    def test_full_handover_keep_occupation_with_reopen(self):
        self.build_base()
        gs = self.call('cell.group-survey', GROUP_PAYLOAD)
        self.assertEqual(gs['state'], 'pending')
        self.assertEqual(gs['reasons'], ['geometry_pending'])
        self.assertEqual(self.state()['gas_well']['G']['mode'], 'pending')
        self.assertEqual(self.state()['survey_group']['GS-AB']['status'], 'open')
        # 待核期间既不能用原授权抽，也不能给 G 签新额度
        self.call('gas.extract', {'well': 'G', 'group': 'grant-G', 'window': 'W1', 'sl': '1',
                                  'liquid_mm': '0', 'condensate_liters': '0', 'methane': '0.5',
                                  'oxygen': '0.01', 'other': '0.49', 'receipt': 'share-G-pending-try'},
                  accepted=False, reason='extraction_unauthorized')
        new_grant = self.call('gas.group', {'id': 'grant-G-new', 'window': 'W1',
                                            'requests': {'G': '1'}},
                              accepted=False, reason='well_capacity')
        self.assertNotIn('grant-G-new:G', self.state()['grant'])
        # 正式层界保持旧确值 1000
        self.assertEqual(self.state()['layer']['LA']['top'], '1000')

        # A 0.9：本面最不利余容 0.8 -> capacity_exceeded，带保证明细
        a09 = self.call('cell.claim', {'id': 'job-A-09', 'face': 'A', 'kind': 'unload',
                                       'crew': 'crew', 'equipment': 'truck-A-09', 'channels': ['lane-A'],
                                       'category': 'domestic', 'volume': '0.9'},
                        accepted=False, reason='capacity_exceeded')
        guarantee = a09['guarantee']
        self.assertEqual(guarantee['remaining'], '4/5')
        self.assertEqual(guarantee['face_remaining'], '4/5')
        self.assertEqual(guarantee['unit_remaining'], '1')
        self.assertEqual(guarantee['unit_worst_usage'], '2')
        self.assertNotIn('job-A-09', self.state()['job'])

        # C 1 m³ 申领 + 实际卸料，均受理
        self.call('cell.claim', {'id': 'job-C-1', 'face': 'C', 'kind': 'unload',
                                 'crew': 'crew', 'equipment': 'truck-C-1', 'channels': ['lane-C'],
                                 'category': 'domestic', 'volume': '1'})
        self.call('cell.unload', {'id': 'batch-C-1', 'job': 'job-C-1', 'face': 'C',
                                  'category': 'domestic', 'mass': '1000', 'volume': '1',
                                  'receipt': 'rcpt-C-1'})
        self.call('cell.finish', {'id': 'job-C-1', 'state': 'finished'})

        # 单元同几何合计后最不利余容为 0：任何新增承诺退回
        more = self.call('cell.claim', {'id': 'job-A-more', 'face': 'A', 'kind': 'unload',
                                        'crew': 'crew', 'equipment': 'truck-A-more',
                                        'channels': ['lane-A'], 'category': 'domestic', 'volume': '0.1'},
                         accepted=False, reason='face_unavailable')
        self.assertIn('no_capacity', more['blockers'])

        # 待核期间压实 / 确值复测先退回
        self.call('cell.claim', {'id': 'cjob-blocked', 'face': 'A', 'kind': 'compact',
                                 'crew': 'crew', 'equipment': 'machine-blocked', 'channels': ['lane-A']})
        blocked_compact = self.call('cell.compact', {'job': 'cjob-blocked', 'face': 'A',
                                                     'batch': 'batch-setup-A', 'layer': 'LA',
                                                     'mass': '1', 'loose': '1', 'volume': '1',
                                                     'receipt': 'rcpt-blocked'},
                                    accepted=False, reason='survey_group_pending')
        self.assertEqual(blocked_compact['group'], 'GS-AB')
        self.call('cell.finish', {'id': 'cjob-blocked', 'state': 'cancelled'})
        blocked_survey = self.call('cell.survey', {'face': 'A',
                                                   'bounds': [{'layer': 'LA', 'bottom': 0, 'top': 1000}],
                                                   'receipt': 'rcpt-survey-blocked'},
                                   accepted=False, reason='survey_group_pending')
        self.assertEqual(blocked_survey['group'], 'GS-AB')

        # 重开数据库：交班查询可见占额与批次
        s2 = self.reopen()
        report = self.report(s2)
        self.assertEqual(report['faces']['A']['occupied_m3'], '1')
        self.assertEqual(report['faces']['B']['occupied_m3'], '1')
        self.assertEqual(report['faces']['C']['occupied_m3'], '1')
        occ = report['branch_occupancy_sl']['BJ:W1']
        self.assertEqual((occ['capacity_sl'], occ['occupied_sl'], occ['extracted_sl'],
                         occ['unused_reserved_sl']), ('10', '10', '4', '6'))
        grow = next(g for g in occ['grants'] if g['grant'] == 'grant-G:G')
        self.assertEqual((grow['state'], grow['well_mode']), ('active', 'pending'))
        self.assertEqual(report['gas_wells_sl']['G:W1'],
                         {'extracted': '4', 'burned': '0', 'unburned': '0', 'pending': '4'})

        # H 申请 6 L：保留占额 -> 支路 16 > 10 被拒
        h = s2.execute('gas.group', {'request': 'h-apply', 'at': self.when.isoformat(),
                                     'id': 'grant-H', 'window': 'W1', 'requests': {'H': '6'}})
        self.assertFalse(h['accepted'])
        self.assertEqual(h['reasons'], ['gas_throughput'])
        self.assertEqual(h['branches'], ['BJ'])

        # 矛盾补测退回，范围与占额不变
        bad = s2.execute('cell.group-supplement', {'request': 'bad-supp', 'at': self.when.isoformat(),
                                                   'group': 'GS-AB',
                                                   'readings': {'x': '0', 'y': '100'}})
        self.assertFalse(bad['accepted'])
        self.assertEqual(bad['reasons'], ['survey_group_infeasible'])
        state2 = audit.snapshot(s2.db)
        self.assertEqual(state2['survey_group']['GS-AB']['status'], 'open')
        self.assertEqual(state2['survey_group']['GS-AB']['domains']['x'], ['-200', '200'])
        self.assertEqual(state2['survey_group']['GS-AB']['supplements'], [])
        self.assertEqual(state2['grant']['grant-G:G']['remaining'], '6')

        # 合法补测 x=0 -> 唯一落界 -> G 恢复
        ok = s2.execute('cell.group-supplement', {'request': 'ok-supp', 'at': self.when.isoformat(),
                                                   'group': 'GS-AB', 'readings': {'x': '0'}})
        self.assertTrue(ok['accepted'], ok)
        self.assertEqual(ok['state'], 'resolved')
        self.assertEqual(ok['resolved']['LA'], {'bottom': '0', 'top': '1000'})
        self.assertEqual(ok['resolved']['LB'], {'bottom': '0', 'top': '1000'})
        self.assertEqual(ok['gas']['G']['state'], 'available')
        self.assertEqual(audit.snapshot(s2.db)['gas_well']['G']['mode'], 'available')

        # G 用原授权兑现 6 L
        ext = s2.execute('gas.extract', {'request': 'g-extract-6', 'at': self.when.isoformat(),
                                         'well': 'G', 'group': 'grant-G', 'window': 'W1', 'sl': '6',
                                         'liquid_mm': '0', 'condensate_liters': '0',
                                         'methane': '0.5', 'oxygen': '0.01', 'other': '0.49',
                                         'receipt': 'share-G-6'})
        self.assertTrue(ext['accepted'], ext)
        self.assertEqual(ext['state'], 'available')

        # 再次重开核对持久化结果
        s3 = Store(self.path)
        s3.init()
        report3 = audit.audit(s3.db)
        self.assertTrue(report3['consistent'], report3['differences'])
        self.assertEqual(report3['gas_wells_sl']['G:W1']['extracted'], '10')
        occ3 = report3['branch_occupancy_sl']['BJ:W1']
        self.assertEqual((occ3['capacity_sl'], occ3['occupied_sl'], occ3['extracted_sl']),
                         ('10', '10', '10'))
        shares = audit.snapshot(s3.db)['gas_share']
        self.assertEqual(shares['share-G-4']['sl'], '4')
        self.assertEqual((shares['share-G-4']['branch'], shares['share-G-4']['flare'],
                          shares['share-G-4']['window']), ('BJ', 'F', 'W1'))
        self.assertEqual(shares['share-G-6']['sl'], '6')
        grant = audit.snapshot(s3.db)['grant']['grant-G:G']
        self.assertEqual((grant['remaining'], grant['extracted'], grant['state']),
                         ('0', '10', 'finished'))
        self.assertEqual(audit.snapshot(s3.db)['batch']['batch-C-1']['received_volume'], '1')
        self.assertEqual(report3['faces']['C']['occupied_m3'], '1')
        s3.db.close()


class TestConfirmedOutOfBoundsRepair(GroupScenario):
    def test_x_minus_100_confirms_screen_out_and_closes_quota(self):
        self.build_base()
        self.call('cell.group-survey', GROUP_PAYLOAD)
        supp = self.call('cell.group-supplement', {'group': 'GS-AB', 'readings': {'x': '-100'}})
        self.assertEqual(supp['state'], 'resolved')
        self.assertEqual(supp['resolved']['LA'], {'bottom': '0', 'top': '900'})
        self.assertEqual(supp['resolved']['LB'], {'bottom': '0', 'top': '1100'})
        g_result = supp['gas']['G']
        self.assertEqual(g_result['state'], 'stopped')
        self.assertIn('screen_outside_layer', g_result['reasons'])
        self.assertIn('repair_required', g_result['reasons'])
        state = self.state()
        self.assertEqual(state['gas_well']['G']['mode'], 'stopped')
        self.assertTrue(state['gas_well']['G']['repair_required'])
        grant = state['grant']['grant-G:G']
        self.assertEqual(str(grant['remaining']), '0')
        self.assertEqual(grant['state'], 'closed')
        self.assertEqual(grant['extracted'], '4')
        self.assertEqual(state['gas_share']['share-G-4']['sl'], '4')
        report = self.report()
        self.assertEqual(report['gas_wells_sl']['G:W1']['extracted'], '4')
        # 既有修井入口仍可办理
        repair = self.call('gas.repair', {'well': 'G', 'screen_low': '100', 'screen_high': '800',
                                           'condensate_liters': '0', 'receipt': 'repair-G-1'})
        self.assertTrue(repair['accepted'])


class TestGroupRulesAndSolver(GroupScenario):
    def test_infeasible_first_report_scope_and_immediate_unique_resolution(self):
        self.build_base()
        # 首报约束自相矛盾：x-y=1000，而区间各 ±200
        bad = dict(GROUP_PAYLOAD, id='GS-BAD',
                   constraints=[{'a': 'x', 'b': 'y', 'delta': '1000'}])
        r = self.call('cell.group-survey', bad, accepted=False, reason='survey_group_infeasible')
        self.assertEqual(r['object'], 'GS-BAD')
        self.assertNotIn('GS-BAD', self.state().get('survey_group', {}))
        self.assertIsNone(self.state()['face']['A'].get('survey_group'))

        # 层序与正式层不一致 -> 范围退回
        scope = dict(GROUP_PAYLOAD, id='GS-SCOPE',
                     bounds=[{'face': 'A', 'layers': [
                         {'layer': 'LA', 'bottom': '0', 'top': '1000'},
                         {'layer': 'LA2', 'bottom': '1000', 'top': '2000'}]}],
                     constraints=[])
        self.call('cell.group-survey', scope, accepted=False, reason='survey_group_scope')

        # 首报即给单值区间且闭合一致 -> 全组唯一，一次落界并复核 G 合格
        unique = dict(GROUP_PAYLOAD, id='GS-ONE',
                      errors={'x': {'low': '0', 'high': '0'}, 'y': {'low': '0', 'high': '0'}})
        resolved = self.call('cell.group-survey', unique)
        self.assertEqual(resolved['state'], 'resolved')
        self.assertEqual(resolved['resolved']['LA']['top'], '1000')
        self.assertEqual(self.state()['layer']['LA']['geometry'], 2)
        self.assertEqual(self.state()['survey_group']['GS-ONE']['status'], 'resolved')
        self.assertEqual(self.state()['gas_well']['G']['mode'], 'available')

    def test_supplement_must_narrow_and_duplicate_group_rejected(self):
        self.build_base()
        self.call('cell.group-survey', GROUP_PAYLOAD)
        dup = self.call('cell.group-survey', GROUP_PAYLOAD, accepted=False,
                        reason='survey_group_exists')
        self.assertEqual(dup['object'], 'GS-AB')
        widening = self.call('cell.group-supplement',
                             {'group': 'GS-AB', 'intervals': {'x': {'low': '-300', 'high': '300'}}},
                             accepted=False, reason='survey_group_not_narrowing')
        self.assertEqual(widening['name'], 'x')
        # 对已解决组补测被拒
        self.call('cell.group-supplement', {'group': 'GS-AB', 'readings': {'x': '0'}})
        closed = self.call('cell.group-supplement', {'group': 'GS-AB', 'readings': {'x': '1'}},
                           accepted=False, reason='survey_group_closed')
        self.assertEqual(closed['group'], 'GS-AB')

    def test_grouped_payload_via_exact_survey_entry(self):
        from landfill_ops import cell
        # 同义命令名指向同一办理函数
        self.assertIs(cell.ACTIONS['survey-group'], cell.ACTIONS['group-survey'])
        self.assertIs(cell.ACTIONS['survey-supplement'], cell.ACTIONS['group-supplement'])
        self.build_base()
        # 带 errors 的 cell.survey 申报委托给成组复测办理（receipt 满足确值复测入口约定）
        payload = dict(GROUP_PAYLOAD, id='GS-ALIAS', receipt='rcpt-alias-survey')
        r = self.call('cell.survey', payload)
        self.assertEqual(r['state'], 'pending')
        self.assertEqual(self.state()['survey_group']['GS-ALIAS']['status'], 'open')
        self.assertEqual(self.state()['gas_well']['G']['mode'], 'pending')

    def test_flat_bounds_shape_matches_exact_survey_convention(self):
        self.build_base()
        flat = {'id': 'GS-FLAT', 'face': 'A',
                'errors': {'x': {'low': '-200', 'high': '200'}},
                'bounds': [{'layer': 'LA', 'bottom': '0',
                            'top': {'base': '1000', 'error': 'x', 'sign': 1}}]}
        r = self.call('cell.group-survey', flat)
        self.assertEqual(r['state'], 'pending')
        doc = self.state()['survey_group']['GS-FLAT']
        self.assertEqual(doc['bounds'], [{'face': 'A', 'layers': [
            {'layer': 'LA', 'bottom': {'c': '0', 'coef': {}},
             'top': {'c': '1000', 'coef': {'x': '1'}}}]}])
        self.assertEqual(self.state()['gas_well']['G']['mode'], 'pending')

    def test_solver_couples_faces_on_one_assignment(self):
        from fractions import Fraction
        from landfill_ops.survey_group import analyze_doc, group_face_volume_expr, _normalize_request
        doc = _normalize_request({**GROUP_PAYLOAD, 'request': 'solver', 'at': '2044-01-01T00:00:00Z'})
        analysis = analyze_doc(doc)
        self.assertTrue(analysis.feasible)
        expr_a = group_face_volume_expr(doc, 'A', 1)
        self.assertEqual(analysis.minmax(expr_a), (Fraction(4, 5), Fraction(6, 5)))
        expr_b = group_face_volume_expr(doc, 'B', 1)
        # 同一份赋值下 A+B 恒为 2：不能把各面最大相加得到 2.4
        total = {'c': expr_a['c'] + expr_b['c'], 'coef': dict(expr_a['coef'])}
        for name, coef in expr_b['coef'].items():
            total['coef'][name] = total['coef'].get(name, 0) + coef
        self.assertEqual(analysis.minmax(total), (Fraction(2), Fraction(2)))
        # 矛盾约束无解
        contradiction = dict(doc, domains={'x': ['0', '0'], 'y': ['100', '100']})
        self.assertFalse(analyze_doc(contradiction).feasible)


class TestCLIDrillEntry(unittest.TestCase):
    """运行 scripts/group_handover_drill.py：每条命令都是 CLI 子进程。"""

    def test_drill_script_passes(self):
        script = ROOT / 'scripts' / 'group_handover_drill.py'
        with TemporaryDirectory() as td:
            main_db = Path(td) / 'main.sqlite'
            bad_db = Path(td) / 'bad.sqlite'
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            proc = subprocess.run([sys.executable, '-B', str(script),
                                   '--db', str(main_db), '--bad-db', str(bad_db)],
                                  cwd=str(ROOT), env=env, capture_output=True, text=True,
                                  timeout=300)
            self.assertEqual(proc.returncode, 0,
                             f'stdout tail:\n{proc.stdout[-5000:]}\nstderr:\n{proc.stderr[-3000:]}')
            self.assertIn('DRILL OK', proc.stdout)
            self.assertIn('失败 0 项', proc.stdout)
            # 演练产物库确实存在且审计平衡
            report = audit.audit(Store(main_db).db)
            self.assertTrue(report['consistent'], report['differences'])


if __name__ == '__main__':
    unittest.main()
