#!/usr/bin/env python3
"""成组复测交班演练：全程经 ``python3 -B -m landfill_ops`` 现有命令入口。

用法：
    python3 -B scripts/group_handover_drill.py --db /tmp/group-main.sqlite \
        --bad-db /tmp/group-bad.sqlite

主账（保留支路占额的默认做法）按题面顺序演练 A/B/C 容量、G/H 气井、
矛盾补测退回、x=0 唯一落界后兑现 G 原授权 6 L。
``--bad-db`` 账演练补测确定 x=-100 时 G 进入既有修井限制、未用额度关闭、
已抽 4 L 与来源份额保留。任何断言失败以非零退出码结束。
"""
import argparse
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self):
        self.when = datetime(2044, 1, 1, tzinfo=timezone.utc)
        self.n = 0

    def next(self):
        self.n += 1
        self.when += timedelta(minutes=1)
        return self.when.isoformat(timespec='seconds').replace('+00:00', 'Z')


class Drill:
    def __init__(self, db_path, label):
        self.db = Path(db_path)
        self.label = label
        self.clock = Clock()
        self.seq = 0
        self.checks = []
        self.request_dir = Path(tempfile.mkdtemp(prefix='group-handover-'))
        atexit.register(shutil.rmtree, str(self.request_dir), True)

    def check(self, condition, label, detail=None):
        self.checks.append((bool(condition), label, detail))
        mark = 'PASS' if condition else 'FAIL'
        print(f'  [{mark}] {label}' + (f' :: {detail}' if detail is not None and not condition else ''))
        if not condition:
            print(f'         detail={json.dumps(detail, ensure_ascii=False, default=str)[:800]}')
        return condition

    def _run(self, args, payload=None):
        if payload is not None:
            self.seq += 1
            path = self.request_dir / f'req-{self.seq:03d}.json'
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            args = args + ['--file', str(path)]
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.run([sys.executable, '-B', '-m', 'landfill_ops',
                               '--db', str(self.db), *args],
                              cwd=str(ROOT), env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f'CLI 退出码 {proc.returncode}: {args}\n'
                                 f'stdout={proc.stdout}\nstderr={proc.stderr}')
        lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
        return json.loads(lines[-1])

    def init(self):
        return self._run(['init'])

    def call(self, group, action, data, expect_accepted=True, reason=None):
        payload = {'request': f'{self.label}-{self.seq + 1:03d}-{action}',
                   'at': self.clock.next(), **data}
        reply = self._run([group, action], payload)
        ok = reply.get('accepted') is expect_accepted
        if reason is not None:
            ok = ok and reason in reply.get('reasons', [])
        if not ok:
            raise AssertionError(f'{group}.{action} 裁定不符: expect_accepted={expect_accepted} '
                                 f'reason={reason} -> {json.dumps(reply, ensure_ascii=False)[:1200]}')
        return reply

    def audit(self):
        return self._run(['audit'])

    def show(self, group, key):
        return self._run([group, 'show', '--id', key])

    def show_object(self, group, key, kind):
        # audit.show 对 --id 的返回是 objects: {kind: 命中的行}
        return self.show(group, key)['objects'].get(kind)


def configure_base(d: Drill):
    """配置液体/单元/分面、旧 1000mm 层 LA/LB、气资产与 G 的 10L 授权+4L 实抽。"""
    d.init()
    liquid_cfg = {
        'wells': {w: {'category': 'raw', 'zero_mm': 0, 'mm_per_l': 1,
                      'limit_mm': 80, 'recover_mm': 60, 'tolerance_mm': 0,
                      'drain_ok': True}
                  for w in ('WA', 'WB', 'WC')}}
    lr = d.call('liquid', 'configure', liquid_cfg)
    lseq = lr['seq']

    d.call('cell', 'configure', {
        'units': {'U': {'capacity': '3', 'categories': ['domestic']}},
        'faces': {
            'A': {'unit': 'U', 'well': 'WA', 'area': '1', 'capacity': '2', 'base_mm': '0',
                  'channels': ['lane-A'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}},
            'B': {'unit': 'U', 'well': 'WB', 'area': '1', 'capacity': '2', 'base_mm': '0',
                  'channels': ['lane-B'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}},
            'C': {'unit': 'U', 'well': 'WC', 'area': '1', 'capacity': '1', 'base_mm': '0',
                  'channels': ['lane-C'], 'coefficients': {'bare': '1', 'covered': '1', 'damaged': '1'}},
        }})

    for face, well, lane in (('A', 'WA', 'lane-A'), ('B', 'WB', 'lane-B'), ('C', 'WC', 'lane-C')):
        d.call('cell', 'inspect', {'face': face, 'scope': 'liner', 'ok': True})
        d.call('cell', 'inspect', {'face': face, 'scope': 'drain', 'well': well, 'ok': True})
        hi = d.call('liquid', 'inspect', {'well': well, 'mm': '0', 'generation': 1,
                                          'balance_seq': lseq})
        d.check(hi.get('state') == 'verified', f'{face} 液头证据核验通过', hi)
        act = d.call('cell', 'activate', {'face': face})
        d.check(act.get('state') == 'open', f'{face} 启用后可接纳', act)

    seed_layer(d, 'A', 'lane-A', 'LA')
    seed_layer(d, 'B', 'lane-B', 'LB')

    d.call('gas', 'configure', {
        'flares': {'F': {'capacity': '100'}},
        'branches': {'BJ': {'flare': 'F', 'capacity': '10'}},
        'existing_layers': {'LH': {'bottom': '0', 'top': '2000', 'basis': 'outside-profile'}},
        'wells': {
            'G': {'layer': 'LA', 'branch': 'BJ', 'sump': 'WA', 'margin_mm': '0',
                  'oxygen_limit': '0.02', 'oxygen_stop': '0.05', 'liquid_stop': '20',
                  'vacuum_min': '1', 'vacuum_max': '100', 'max_sl': '10', 'limited_sl': '5'},
            'H': {'layer': 'LH', 'branch': 'BJ', 'sump': 'WC', 'margin_mm': '0',
                  'oxygen_limit': '0.02', 'oxygen_stop': '0.05', 'liquid_stop': '20',
                  'vacuum_min': '1', 'vacuum_max': '100', 'max_sl': '10', 'limited_sl': '5'},
        }})

    obs_g = {'layer': 'LA', 'geometry': 1, 'repair_generation': 0, 'mouth_mm': '2000',
             'depth_mm': '2000', 'screen_low': '850', 'screen_high': '950', 'vacuum_pa': '10',
             'methane': '0.5', 'oxygen': '0.01', 'other': '0.49', 'liquid_mm': '0'}
    og = d.call('gas', 'observe', {'well': 'G', **obs_g})
    d.check(og.get('state') == 'available', '复测前 G 筛管 850-950 对旧层顶 1000 合格', og)
    obs_h = {**obs_g, 'well': 'H', 'layer': 'LH', 'screen_low': '100', 'screen_high': '1900'}
    oh = d.call('gas', 'observe', obs_h)
    d.check(oh.get('state') == 'available', '复测范围外 H 井况合格', oh)

    grp = d.call('gas', 'group', {'id': 'grant-G', 'window': 'W1', 'requests': {'G': '10'}})
    d.check(grp.get('accepted') is True and grp['branches']['BJ']['allocated'] == '10',
            '支路 BJ 容量 10 给 G 签本窗 10 升', grp.get('branches'))
    ext4 = d.call('gas', 'extract', {
        'well': 'G', 'group': 'grant-G', 'window': 'W1', 'sl': '4', 'liquid_mm': '0',
        'condensate_liters': '0', 'methane': '0.5', 'oxygen': '0.01', 'other': '0.49',
        'receipt': 'share-G-4'})
    d.check(ext4.get('state') == 'available', 'G 已实际抽过 4 升', ext4)
    grant = d.show_object('gas', 'grant-G:G', 'grant')
    d.check(grant and grant['remaining'] == '6' and grant['extracted'] == '4'
            and grant['state'] == 'active', 'G 原授权剩 6 升未用', grant)


def seed_layer(d: Drill, face, lane, layer_id):
    d.call('cell', 'claim', {'id': f'job-setup-{face}', 'face': face, 'kind': 'unload',
                             'crew': 'crew', 'equipment': f'truck-setup-{face}', 'channels': [lane],
                             'category': 'domestic', 'volume': '1'})
    d.call('cell', 'unload', {'id': f'batch-setup-{face}', 'job': f'job-setup-{face}',
                              'face': face, 'category': 'domestic', 'mass': '1000', 'volume': '1',
                              'receipt': f'rcpt-setup-batch-{face}'})
    d.call('cell', 'finish', {'id': f'job-setup-{face}', 'state': 'finished'})
    d.call('cell', 'claim', {'id': f'cjob-setup-{face}', 'face': face, 'kind': 'compact',
                             'crew': 'crew', 'equipment': f'machine-setup-{face}', 'channels': [lane]})
    d.call('cell', 'compact', {'job': f'cjob-setup-{face}', 'face': face,
                               'batch': f'batch-setup-{face}', 'layer': layer_id,
                               'mass': '1000', 'loose': '1', 'volume': '1',
                               'receipt': f'rcpt-setup-compact-{face}'})
    d.call('cell', 'finish', {'id': f'cjob-setup-{face}', 'state': 'finished'})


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
    'receipt': 'rcpt-group-GS-AB',
}


def run_main(db_path):
    print(f'\n=== 主账（默认：保留 G 支路占额并暂停兑现） {db_path} ===')
    d = Drill(db_path, 'main')
    configure_base(d)

    print('-- 提交成组复测 GS-AB（x,y∈[-200,200], x-y=0）--')
    gs = d.call('cell', 'group-survey', GROUP_PAYLOAD)
    d.check(gs.get('state') == 'pending' and 'geometry_pending' in gs.get('reasons', []),
            '首报有解但未定值 -> 待核，正式层界保留', gs)
    ep = gs['group']['evaluation']['endpoints']
    d.check(ep['LA:top']['min_mm'] == '800' and ep['LA:top']['max_mm'] == '1200',
            'A 层顶可能区间 800..1200mm', ep['LA:top'])
    d.check(ep['LB:top']['min_mm'] == '800' and ep['LB:top']['max_mm'] == '1200',
            'B 层顶可能区间 800..1200mm（耦合后单元合计恒为 2.0 m³）', ep['LB:top'])

    gw = d.show_object('gas', 'G', 'gas_well')
    d.check(gw['mode'] == 'pending' and gw['reasons'] == ['geometry_pending'],
            'G 在部分可能几何越界 -> pending 待核（非修井）', gw)

    print('-- A 申领 0.9 m³：本面最不利余容仅 0.8 --')
    a09 = d.call('cell', 'claim', {'id': 'job-A-09', 'face': 'A', 'kind': 'unload',
                                   'crew': 'crew', 'equipment': 'truck-A-09', 'channels': ['lane-A'],
                                   'category': 'domestic', 'volume': '0.9'},
                 expect_accepted=False, reason='capacity_exceeded')
    g = a09.get('guarantee', {})
    d.check(g.get('remaining') == '4/5' and g.get('face_remaining') == '4/5'
            and g.get('unit_remaining') == '1' and g.get('unit_worst_usage') == '2',
            'A 0.9 被最不利本面余容 0.8 退回，单元同几何最不利占用 2.0', g)

    print('-- C 申领并实际卸料 1 m³（单元耦合最不利余容恰为 1）--')
    cclaim = d.call('cell', 'claim', {'id': 'job-C-1', 'face': 'C', 'kind': 'unload',
                                      'crew': 'crew', 'equipment': 'truck-C-1', 'channels': ['lane-C'],
                                      'category': 'domestic', 'volume': '1'})
    d.check(cclaim.get('accepted') is True, 'C 申领 1 m³ 受理', cclaim)
    cunload = d.call('cell', 'unload', {'id': 'batch-C-1', 'job': 'job-C-1', 'face': 'C',
                                        'category': 'domestic', 'mass': '1000', 'volume': '1',
                                        'receipt': 'rcpt-C-1'})
    d.check(cunload.get('accepted') is True, 'C 实际卸料 1 m³ 入账批次 batch-C-1', cunload)
    d.call('cell', 'finish', {'id': 'job-C-1', 'state': 'finished'})

    print('-- 此后同单元任何新增卸料承诺都因无余容退回 --')
    more = d.call('cell', 'claim', {'id': 'job-A-more', 'face': 'A', 'kind': 'unload',
                                    'crew': 'crew', 'equipment': 'truck-A-more', 'channels': ['lane-A'],
                                    'category': 'domestic', 'volume': '0.1'},
                  expect_accepted=False, reason='face_unavailable')
    d.check('no_capacity' in more.get('blockers', []),
            'C 占 1 后单元最不利余容 0，A 新增承诺被 no_capacity 退回', more.get('blockers'))

    print('-- 待核期间压实组内层界 / 另一次确值复测均先退回 --')
    d.call('cell', 'claim', {'id': 'cjob-blocked-A', 'face': 'A', 'kind': 'compact',
                             'crew': 'crew', 'equipment': 'machine-blocked', 'channels': ['lane-A']})
    compact_blocked = d.call('cell', 'compact', {'job': 'cjob-blocked-A', 'face': 'A',
                                                 'batch': 'batch-setup-A', 'layer': 'LA',
                                                 'mass': '1', 'loose': '1', 'volume': '1',
                                                 'receipt': 'rcpt-blocked-compact'},
                             expect_accepted=False, reason='survey_group_pending')
    d.check(compact_blocked.get('group') == 'GS-AB', '涉及组内层界的压实被退回', compact_blocked)
    d.call('cell', 'finish', {'id': 'cjob-blocked-A', 'state': 'cancelled'})
    survey_blocked = d.call('cell', 'survey', {'face': 'A',
                                               'bounds': [{'layer': 'LA', 'bottom': '0', 'top': '1000'}],
                                               'receipt': 'rcpt-blocked-survey'},
                            expect_accepted=False, reason='survey_group_pending')
    d.check(survey_blocked.get('group') == 'GS-AB', '另一次确值复测被退回', survey_blocked)

    print('-- 重开数据库后的交班查询（独立进程读取 SQLite）--')
    report = d.audit()
    d.check(report['consistent'] is True and not report['differences'], '审计分录全部平衡',
            report['differences'])
    faces = report['faces']
    d.check(faces['A']['occupied_m3'] == '1' and faces['B']['occupied_m3'] == '1',
            '正式层界仍是旧确值 A=B=1.0 m³（待核不改正式层）',
            {k: faces[k]['occupied_m3'] for k in ('A', 'B', 'C')})
    d.check(faces['C']['occupied_m3'] == '1', 'C 已入账批次计 1.0 m³', faces['C'])
    occ = report['branch_occupancy_sl']['BJ:W1']
    ggrant = next(g for g in occ['grants'] if g['grant'] == 'grant-G:G')
    d.check(occ['capacity_sl'] == '10' and occ['occupied_sl'] == '10'
            and occ['extracted_sl'] == '4' and occ['unused_reserved_sl'] == '6'
            and ggrant['state'] == 'active' and ggrant['well_mode'] == 'pending',
            '交班查询可见：G 未用 6 L 仍占支路（保留占额策略），已抽 4 L', occ)
    d.check(report['gas_wells_sl'].get('G:W1') == {'extracted': '4', 'burned': '0',
                                                   'unburned': '0', 'pending': '4'},
            'G 本窗已抽 4 L 的来源份额可查', report['gas_wells_sl'].get('G:W1'))
    gs_show = d.show_object('cell', 'GS-AB', 'survey_group')
    d.check(gs_show and gs_show['status'] == 'open', '成组复测身份 GS-AB 可经 show 引用', gs_show)

    print('-- 重开后先给范围外 H 申请本窗 6 L --')
    hclaim = d.call('gas', 'group', {'id': 'grant-H', 'window': 'W1', 'requests': {'H': '6'}},
                     expect_accepted=False, reason='gas_throughput')
    d.check(hclaim.get('branches') == ['BJ'],
            '保留占额：G 的 10 L 占额使 BJ 合计 16 > 10，H 申请被拒', hclaim)

    print('-- 先交矛盾补测 x=0,y=100（与 x-y=0 冲突）--')
    bad_supp = d.call('cell', 'group-supplement',
                      {'group': 'GS-AB', 'readings': {'x': '0', 'y': '100'}},
                      expect_accepted=False, reason='survey_group_infeasible')
    d.check(bad_supp.get('group') == 'GS-AB', '矛盾补测被退回', bad_supp)
    gs_after_bad = d.show_object('cell', 'GS-AB', 'survey_group')
    d.check(gs_after_bad['status'] == 'open'
            and gs_after_bad['domains']['x'] == ['-200', '200']
            and gs_after_bad['domains']['y'] == ['-200', '200']
            and gs_after_bad['supplements'] == [],
            '退回后原测量范围与约束原样有效', gs_after_bad)
    grant_after_bad = d.show_object('gas', 'grant-G:G', 'grant')
    d.check(grant_after_bad['remaining'] == '6' and grant_after_bad['state'] == 'active',
            '退回后 G 当时的支路占额决定仍然有效（6 L 仍占）', grant_after_bad)

    print('-- 合法补测 x=0：闭合推出 y=0，全组层界唯一，一次落正式层界 --')
    ok_supp = d.call('cell', 'group-supplement', {'group': 'GS-AB', 'readings': {'x': '0'}})
    d.check(ok_supp.get('state') == 'resolved'
            and ok_supp['resolved']['LA'] == {'bottom': '0', 'top': '1000'}
            and ok_supp['resolved']['LB'] == {'bottom': '0', 'top': '1000'},
            'x=0 补测收窄至唯一几何并落入正式层界', ok_supp.get('resolved'))
    d.check(ok_supp['gas']['G']['state'] == 'available',
            '落界后按现有规则复核：G 筛管合格恢复 available', ok_supp['gas'].get('G'))
    gw2 = d.show_object('gas', 'G', 'gas_well')
    d.check(gw2['mode'] == 'available', '重开查询确认 G 恢复可抽', gw2)

    print('-- 尝试拿 G 原授权兑现剩余 6 L --')
    ext6 = d.call('gas', 'extract', {
        'well': 'G', 'group': 'grant-G', 'window': 'W1', 'sl': '6', 'liquid_mm': '0',
        'condensate_liters': '0', 'methane': '0.5', 'oxygen': '0.01', 'other': '0.49',
        'receipt': 'share-G-6'})
    d.check(ext6.get('accepted') is True and ext6.get('state') == 'available',
            '补测确认合格后 G 可兑现原授权 6 L', ext6)

    print('-- 最终核对：4+6 抽采、支路 10 上限、来源份额、C 批次 --')
    final = d.audit()
    d.check(final['consistent'] is True and not final['differences'], '最终审计平衡', final['differences'])
    d.check(final['gas_wells_sl']['G:W1']['extracted'] == '10',
            'G 本窗累计抽出 10 L（先前 4 + 本次 6）', final['gas_wells_sl']['G:W1'])
    occf = final['branch_occupancy_sl']['BJ:W1']
    d.check(occf['capacity_sl'] == '10' and occf['occupied_sl'] == '10'
            and occf['extracted_sl'] == '10', '本窗支路上限 10 L 守住', occf)
    g4 = d.show_object('gas', 'share-G-4', 'gas_share')
    d.check(g4 and g4['sl'] == '4' and g4['well'] == 'G' and g4['branch'] == 'BJ'
            and g4['flare'] == 'F' and g4['window'] == 'W1',
            '先前 4 L 的来源份额 share-G-4 及其支路/火炬归属保留', g4)
    g6 = d.show_object('gas', 'share-G-6', 'gas_share')
    d.check(g6 and g6['sl'] == '6', '本次 6 L 来源份额 share-G-6 入账', g6)
    grant_final = d.show_object('gas', 'grant-G:G', 'grant')
    d.check(grant_final['remaining'] == '0' and grant_final['extracted'] == '10'
            and grant_final['state'] == 'finished', 'G 原授权兑现完毕', grant_final)
    batch_c = d.show_object('cell', 'batch-C-1', 'batch')
    d.check(batch_c and batch_c['received_volume'] == '1' and batch_c['loose'] == '1'
            and batch_c['face'] == 'C', 'C 已入账批次 batch-C-1 保住', batch_c)
    d.check(final['faces']['C']['occupied_m3'] == '1', 'C 余容台账仍为已占 1 m³',
            final['faces']['C'])
    return {'checks': d.checks, 'audit_faces': final['faces'],
            'gas_wells_sl': final['gas_wells_sl'], 'branch_occupancy': final['branch_occupancy_sl']}


def run_bad(db_path):
    print(f'\n=== 旁账（补测确定 x=-100，证实 G 越界 -> 修井限制） {db_path} ===')
    d = Drill(db_path, 'bad')
    configure_base(d)
    d.call('cell', 'group-survey', GROUP_PAYLOAD)
    gw = d.show_object('gas', 'G', 'gas_well')
    d.check(gw['mode'] == 'pending', '越界未定值时 G 为待核 pending', gw)

    supp = d.call('cell', 'group-supplement', {'group': 'GS-AB', 'readings': {'x': '-100'}})
    d.check(supp.get('state') == 'resolved'
            and supp['resolved']['LA'] == {'bottom': '0', 'top': '900'}
            and supp['resolved']['LB'] == {'bottom': '0', 'top': '1100'},
            'x=-100 唯一落界：A 顶 900（低于筛管顶 950），B 顶 1100', supp.get('resolved'))
    d.check(supp['gas']['G']['state'] == 'stopped'
            and {'screen_outside_layer', 'repair_required'} <= set(supp['gas']['G']['reasons']),
            'G 进入既有修井限制（screen_outside_layer + repair_required）', supp['gas'].get('G'))
    gw2 = d.show_object('gas', 'G', 'gas_well')
    d.check(gw2['mode'] == 'stopped' and 'repair_required' in gw2.get('reasons', []),
            '重开查询确认 G 停井待修', gw2)
    grant = d.show_object('gas', 'grant-G:G', 'grant')
    d.check(str(grant['remaining']) == '0' and grant['state'] == 'closed'
            and str(grant['extracted']) == '4', '未用 6 L 授权关闭，已抽 4 L 计数保留', grant)
    share4 = d.show_object('gas', 'share-G-4', 'gas_share')
    d.check(share4 and share4['sl'] == '4' and share4['remaining'] == '4',
            '先前抽出的 4 L 及来源份额保留', share4)
    report = d.audit()
    d.check(report['consistent'] is True and not report['differences'], '旁账审计平衡',
            report['differences'])
    d.check(report['gas_wells_sl'].get('G:W1', {}).get('extracted') == '4',
            '旁账 G 本窗抽采仍为 4 L', report['gas_wells_sl'].get('G:W1'))
    # 既有修井入口照常办理
    repair = d.call('gas', 'repair', {'well': 'G', 'screen_low': '100', 'screen_high': '800',
                                      'condensate_liters': '0', 'receipt': 'repair-G-1'})
    d.check(repair.get('accepted') is True and repair.get('state') == 'stopped',
            '既有 gas.repair 修井工单仍可受理', repair)
    return {'checks': d.checks}


def main():
    parser = argparse.ArgumentParser(description='成组复测交班 CLI 演练')
    parser.add_argument('--db', required=True)
    parser.add_argument('--bad-db', required=True)
    args = parser.parse_args()
    main_result = run_main(args.db)
    bad_result = run_bad(args.bad_db)
    all_checks = main_result['checks'] + bad_result['checks']
    failed = [label for ok, label, _ in all_checks if not ok]
    print('\n' + '=' * 72)
    print(f'共 {len(all_checks)} 项核对，失败 {len(failed)} 项')
    if failed:
        print('失败项：')
        for label in failed:
            print(' -', label)
        sys.exit(1)
    print('DRILL OK：成组复测容量/气井交班全链路经现有命令入口演练通过')
    print(json.dumps({'main_gas': main_result['gas_wells_sl'],
                      'main_branch': main_result['branch_occupancy']},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
