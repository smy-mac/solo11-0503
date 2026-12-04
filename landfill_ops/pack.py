"""压实施工包：签发排序、周转留量、逐道实做核对与中止。

施工包把 geometry 的压实过账（扣原批次松散体积、增目标层几何体积）与 cell 的
余容计算（堆层、松散、覆盖占容加未用卸料承诺）接起来。签发时按各工序的预计成层
体积推演一条能做完的顺序：每走一步都用前一步推演出的批次余额、顶部堆层与覆盖
状态核对原有压实资格，再核对本面和单元的实际占容上限。只要有可行顺序即签发，
不因申报顺序走不通而拒绝整包；签发不扣批次、不生成实做回执。

签发响应给出选中顺序以及从当前起各面和单元各自需要留出的最大周转余容，即剩余
各步相对当前状态的最大净增量。留量只约束新的卸料承诺，不写成已占用的实物；
后续工序才能腾出的空间不按前缀峰值提前算成今天可卸的量。已做步骤入账后，其
之前需要的余容随即释放。

一个单元同时只办一张有效包，每包最多八道工序，使用已申领且仍有效的压实工次。
有效期间同单元未经该包安排的普通压实和新增实体覆盖暂缓，普通卸料仍按已有资格
及留量办理。实做仍走原压实入口，按已签顺序逐道交回执：工次、批次、堆层和原料
份额须与签发内容一致，成层体积以回执实测值为准且须落在申报区间内；实测即使
通过既有检查，只要入账后剩余工序在申报区间下界内也无法继续，即退回该次登记并
指出受影响的工序。已有压实工次被结束或暂停，或原入口受理的复测及覆盖证据使
公布的剩余步骤无法执行时，包中止并释放余下留量，此前确认的实做和新收到的
证据保留。没有有效包的单元照常办理。
"""
from collections import defaultdict
from copy import deepcopy
from fractions import Fraction

from .store import Rejected, identity, q, qty, require

MAX_STEPS = 8
QUANTITIES = ('loose', 'mass', 'volume', 'min_volume', 'max_volume')


def _parse(tx, d):
    raw = d.get('steps')
    require(type(raw) is list and bool(raw), 'invalid_steps')
    require(len(raw) <= MAX_STEPS, 'too_many_steps')
    steps, declared, unit = {}, [], None
    for row in raw:
        sid = identity(row['id'])
        require(sid not in steps, 'duplicate_step', step=sid)
        face = tx.get('face', row['face'])
        unit = face['unit'] if unit is None else unit
        require(face['unit'] == unit, 'unit_mismatch', step=sid)
        job = tx.get('job', row['job'])
        require(job['kind'] == 'compact' and job['state'] == 'active' and job['face'] == row['face'],
                'wrong_job_scope', step=sid)
        batch = tx.get('batch', row['batch'])
        require(batch['face'] == row['face'], 'batch_wrong_face', step=sid)
        loose, mass = qty(row['loose'], True), qty(row['mass'], True)
        volume, low, high = (qty(row[key], True) for key in ('volume', 'min_volume', 'max_volume'))
        require(low <= volume <= high, 'range_invalid', step=sid)
        require(mass * q(batch['received_volume']) == loose * q(batch['received_mass']),
                'batch_share_mismatch', step=sid)
        after = row.get('after', [])
        require(type(after) is list, 'invalid_predecessors', step=sid)
        after = [identity(x) for x in after]
        require(len(set(after)) == len(after), 'invalid_predecessors', step=sid)
        identity(row['layer'])
        steps[sid] = {'after': after, 'face': row['face'], 'job': row['job'], 'batch': row['batch'],
                      'layer': row['layer'], 'loose': loose, 'mass': mass,
                      'volume': volume, 'min_volume': low, 'max_volume': high}
        declared.append(sid)
    for sid, step in steps.items():
        require(all(p in steps and p != sid for p in step['after']), 'unknown_predecessor', step=sid)
    return steps, declared, unit


def _stored(steps):
    return {sid: {**step, **{key: str(step[key]) for key in QUANTITIES}} for sid, step in steps.items()}


def _typed(stored):
    return {sid: {**step, **{key: q(step[key]) for key in QUANTITIES}} for sid, step in stored.items()}


def _model(tx, unit):
    """单元当前实物状态的轻量投影，供签发推演与实做核对。"""
    faces = {key: row for key, row in tx.all('face').items() if row['unit'] == unit}
    model = {'unit_capacity': q(tx.get('unit', unit)['capacity']),
             'faces': {}, 'batches': {}, 'layers': {}, 'jobs': {}}
    for key, face in faces.items():
        model['faces'][key] = {'area': q(face['area']), 'capacity': q(face['capacity']),
                               'base_mm': q(face['base_mm']), 'coverage': face['coverage'],
                               'survey': bool(face.get('survey_issue')),
                               'cover': Fraction(0), 'commits': Fraction(0)}
    for key, batch in tx.all('batch').items():
        if batch['face'] in faces:
            model['batches'][key] = {'face': batch['face'], 'loose': q(batch['loose']), 'mass': q(batch['mass'])}
    for key, layer in tx.all('layer').items():
        if layer['face'] in faces:
            model['layers'][key] = {'face': layer['face'], 'order': layer['order'],
                                    'bottom': q(layer['bottom']), 'top': q(layer['top'])}
    for key, cover in tx.all('cover').items():
        if cover['face'] in faces:
            model['faces'][cover['face']]['cover'] += q(cover['volume'])
    for key, job in tx.all('job').items():
        if job['face'] in faces:
            model['jobs'][key] = {'face': job['face'], 'kind': job['kind'], 'state': job['state']}
            if job['state'] == 'active':
                model['faces'][job['face']]['commits'] += q(job['remaining'])
    return model


def _remaining(model, face_id):
    """与 cell.remaining 同口径：本面余容与单元余容取小。"""
    usages = {}
    for key, face in model['faces'].items():
        loose = sum(batch['loose'] for batch in model['batches'].values() if batch['face'] == key)
        solid = sum((layer['top'] - layer['bottom']) * face['area'] / 1000
                    for layer in model['layers'].values() if layer['face'] == key)
        usages[key] = loose + solid + face['cover'] + face['commits']
    return min(model['faces'][face_id]['capacity'] - usages[face_id],
               model['unit_capacity'] - sum(usages.values()))


def _check(model, steps, sid, volume):
    """按 geometry.compact 的资格与 cell 的余容上限核对一道工序。"""
    step = steps[sid]
    face_id = step['face']
    face = model['faces'][face_id]
    job = model['jobs'].get(step['job'])
    if job is None or job['state'] != 'active' or job['face'] != face_id or job['kind'] != 'compact':
        return 'wrong_job_scope'
    if face['survey']:
        return 'geometry_pending'
    batch = model['batches'].get(step['batch'])
    if batch is None or batch['face'] != face_id:
        return 'batch_wrong_face'
    if step['loose'] > batch['loose'] or step['mass'] > batch['mass']:
        return 'batch_spent'
    owned = sorted((layer for layer in model['layers'].values() if layer['face'] == face_id),
                   key=lambda layer: layer['order'])
    layer = model['layers'].get(step['layer'])
    if layer is not None and (not owned or owned[-1] is not layer or face['coverage'] != 'bare'):
        return 'layer_unavailable'
    if volume > step['loose'] + _remaining(model, face_id):
        return 'capacity_exceeded'
    return None


def _apply(model, steps, sid, volume):
    step = steps[sid]
    face_id = step['face']
    face = model['faces'][face_id]
    batch = model['batches'][step['batch']]
    batch['loose'] -= step['loose']
    batch['mass'] -= step['mass']
    layer = model['layers'].get(step['layer'])
    if layer is not None:
        layer['top'] += volume * 1000 / face['area']
        return
    owned = sorted((row for row in model['layers'].values() if row['face'] == face_id),
                   key=lambda row: row['order'])
    bottom = owned[-1]['top'] if owned else face['base_mm']
    model['layers'][step['layer']] = {'face': face_id, 'order': len(owned), 'bottom': bottom,
                                      'top': bottom + volume * 1000 / face['area']}
    face['coverage'] = 'bare'


def _first_failure(model, steps, order, pick):
    """按给定顺序逐道核对，返回第一道不可执行的工序及原因。"""
    for sid in order:
        reason = _check(model, steps, sid, pick(steps, sid))
        if reason:
            return sid, reason
        _apply(model, steps, sid, pick(steps, sid))
    return None


def _search(model, steps, declared):
    """在全部可行顺序中选稳定默认：先少占单元余容，再少占各面余容，最后按编号字典序。"""
    best = []

    def dfs(model, order, used, cum_face, cum_unit, peak_face, peak_unit):
        if len(order) == len(steps):
            key = (max(peak_unit, Fraction(0)),
                   sum(max(peak, Fraction(0)) for peak in peak_face.values()), tuple(order))
            if not best or key < best[0]:
                best[:] = [key, list(order)]
            return
        for sid in declared:
            step = steps[sid]
            if sid in used or any(p not in used for p in step['after']):
                continue
            volume = step['volume']
            if _check(model, steps, sid, volume) is not None:
                continue
            child = deepcopy(model)
            _apply(child, steps, sid, volume)
            face_id = step['face']
            net = volume - step['loose']
            dfs(child, order + [sid], used | {sid},
                {**cum_face, face_id: cum_face.get(face_id, Fraction(0)) + net}, cum_unit + net,
                {**peak_face, face_id: max(peak_face.get(face_id, Fraction(0)),
                                           cum_face.get(face_id, Fraction(0)) + net)},
                max(peak_unit, cum_unit + net))

    dfs(model, [], set(), {}, Fraction(0), {}, Fraction(0))
    return best[1] if best else None


def _reserve(steps, order, start=0):
    """剩余各步相对当前状态的最大净增量：按面与单元分别取前缀峰值。"""
    cum_face, peak_face = defaultdict(Fraction), defaultdict(Fraction)
    cum_unit = peak_unit = Fraction(0)
    for sid in order[start:]:
        step = steps[sid]
        net = step['volume'] - step['loose']
        cum_face[step['face']] += net
        cum_unit += net
        peak_face[step['face']] = max(peak_face[step['face']], cum_face[step['face']])
        peak_unit = max(peak_unit, cum_unit)
    return {face: peak for face, peak in peak_face.items() if peak > 0}, max(peak_unit, Fraction(0))


def _reserve_view(tx, unit, faces_res, unit_res):
    faces = {key: str(faces_res.get(key, Fraction(0)))
             for key, row in tx.all('face').items() if row['unit'] == unit}
    return {'faces': faces, 'unit': str(unit_res)}


def _active(tx, unit):
    for key, pkg in tx.all('package').items():
        if pkg['unit'] == unit and pkg['state'] == 'active':
            return key, pkg
    return None


def reservation(tx, unit):
    """有效包当前仍要留的周转余容，供普通卸料承诺核减。"""
    found = _active(tx, unit)
    if not found:
        return {}, Fraction(0)
    _, pkg = found
    return _reserve(_typed(pkg['steps']), pkg['order'], len(pkg['done']))


def require_no_active(tx, face_id):
    found = _active(tx, tx.get('face', face_id)['unit'])
    require(found is None, 'package_active', package=found and found[0])


def plan(tx, d):
    """签发施工包：用预计值找一条能做完的顺序，只登记包本身。"""
    steps, declared, unit = _parse(tx, d)
    require(_active(tx, unit) is None, 'package_active')
    order = _search(_model(tx, unit), steps, declared)
    require(order is not None, 'no_feasible_order')
    faces_res, unit_res = _reserve(steps, order)
    reserve = _reserve_view(tx, unit, faces_res, unit_res)
    tx.put('package', d['id'], {'unit': unit, 'state': 'active', 'steps': _stored(steps),
                                'order': order, 'done': [], 'reserve': reserve,
                                'at': tx.at, 'seq': tx.seq}, new=True)
    return {'state': 'active', 'order': order, 'reserve': reserve}


def execute(tx, d):
    """按已签顺序确认一道实做：沿用原压实入口，另核区间与剩余可执行性。"""
    require(d.get('package') is not None and d.get('step') is not None, 'package_incomplete')
    key, sid = identity(d['package']), identity(d['step'])
    pkg = tx.get('package', key)
    require(pkg['state'] == 'active', 'package_not_active')
    steps = _typed(pkg['steps'])
    require(sid in steps, 'unknown_step', step=sid)
    order, done = pkg['order'], pkg['done']
    require(sid == order[len(done)], 'step_out_of_order', step=sid, expected=order[len(done)])
    step = steps[sid]
    require(all(d[field] == step[field] for field in ('face', 'job', 'batch', 'layer')),
            'step_mismatch', step=sid)
    loose, mass, volume = qty(d['loose'], True), qty(d['mass'], True), qty(d['volume'], True)
    require(loose == step['loose'] and mass == step['mass'], 'step_mismatch', step=sid)
    require(step['min_volume'] <= volume <= step['max_volume'], 'volume_out_of_range', step=sid)
    from .geometry import compact
    compact(tx, d)
    rest = order[len(done) + 1:]
    if rest:
        failure = _first_failure(_model(tx, pkg['unit']), steps, rest,
                                 lambda remaining, x: remaining[x]['min_volume'])
        if failure:
            raise Rejected('package_step_stranded', step=failure[0], cause=failure[1])
    done = done + [{'step': sid, 'receipt': d['receipt'], 'volume': str(volume)}]
    state = 'active' if rest else 'completed'
    faces_res, unit_res = _reserve(steps, order, len(done))
    tx.put('package', key, {**pkg, 'done': done, 'state': state,
                            'reserve': _reserve_view(tx, pkg['unit'], faces_res, unit_res)})
    return {'state': state, 'package': key, 'step': sid}


def recheck(tx, face_id):
    """工次结束或复测、覆盖证据入账后复核有效包，无法继续则中止并释放留量。"""
    found = _active(tx, tx.get('face', face_id)['unit'])
    if not found:
        return
    key, pkg = found
    steps = _typed(pkg['steps'])
    rest = pkg['order'][len(pkg['done']):]
    failure = _first_failure(_model(tx, pkg['unit']), steps, rest,
                             lambda remaining, x: remaining[x]['min_volume'])
    if failure:
        tx.put('package', key, {**pkg, 'state': 'aborted',
                                'cause': {'step': failure[0], 'reason': failure[1]},
                                'reserve': _reserve_view(tx, pkg['unit'], {}, Fraction(0)),
                                'closed_at': tx.at})
