"""衬层验收、接纳、施工资源及实际物料。"""
from fractions import Fraction

from .store import identity, number, q, qty, require
from .coupling import head, liquid_blocks, refresh_faces
from . import survey_group


def configure(tx, d):
    for key, row in d.get('units', {}).items():
        tx.put('unit', key, {'capacity': qty(row['capacity'], True), 'categories': [identity(x) for x in row['categories']]}, new=True)
    for key, row in d.get('faces', {}).items():
        tx.get('unit', row['unit'])
        tx.get('well', row['well'])
        if row.get('exception'):
            require(tx.get('position', row['exception'])['category'] == tx.get('position', 'well:' + row['well'])['category'],
                    'liquid_category_mismatch')
        coefficients = {name: qty(row['coefficients'][name]) for name in ('bare', 'covered', 'damaged')}
        require(all(v <= 1 for v in coefficients.values()), 'invalid_coefficient')
        tx.put('face', key, {**row, 'area': qty(row['area'], True), 'capacity': qty(row['capacity'], True),
                             'base_mm': number(row.get('base_mm', 0)), 'coefficients': coefficients,
                             'active': False, 'closed': False, 'coverage': 'bare'}, new=True)
    if 'conflicts' in d:
        for a, b in d['conflicts']:
            identity(a)
            identity(b)
        tx.put('cell_rules', 'site', {'conflicts': d['conflicts']}, new=True)
    refresh_faces(tx)


def usage(tx, face_id, reserve=True, exclude=None):
    face = tx.get('face', face_id)
    loose = sum(q(b['loose']) for b in tx.all('batch').values() if b['face'] == face_id)
    layers = [layer for layer in tx.all('layer').values() if layer['face'] == face_id]
    solid = sum((q(layer['top']) - q(layer['bottom'])) * q(face['area']) / 1000 for layer in layers)
    cover = sum(q(c['volume']) for c in tx.all('cover').values() if c['face'] == face_id)
    promises = sum(q(j['remaining']) for key, j in tx.all('job').items()
                   if key != exclude and j['face'] == face_id and j['state'] == 'active') if reserve else 0
    return loose + solid + cover + promises


def remaining(tx, face_id, exclude=None):
    face = tx.get('face', face_id)
    unit = tx.get('unit', face['unit'])
    if survey_group.unit_has_open_group(tx, face['unit']):
        return survey_group.guaranteed_remaining(tx, face_id, exclude)
    usages = {key: usage(tx, key, exclude=exclude) for key, row in tx.all('face').items() if row['unit'] == face['unit']}
    return min(q(face['capacity']) - usages[face_id], q(unit['capacity']) - sum(usages.values()))


def decision(tx, key, face, exclude=None):
    well = tx.get('well', face['well'])
    reasons = []
    if not face.get('liner', {}).get('ok'):
        reasons.append('liner_unverified')
    if not face.get('drain', {}).get('ok'):
        reasons.append('face_drain_unverified')
    reasons.extend(liquid_blocks(well))
    if face.get('survey_issue'):
        reasons.append('geometry_pending')
    rem = remaining(tx, key, exclude)
    if rem <= 0:
        reasons.append('no_capacity')
    if face['closed']:
        reasons.append('face_closed')
    basis = {'liner': face.get('liner'), 'drain': face.get('drain'), 'well': face['well'],
             'sample': well.get('sample'), 'head_mm': str(head(well)), 'survey_issue': face.get('survey_issue')}
    if face.get('survey_group'):
        basis['survey_group'] = face['survey_group']
    if survey_group.unit_has_open_group(tx, face['unit']):
        basis['geometry_guarantee'] = {
            key: (str(value) if isinstance(value, Fraction) else value)
            for key, value in survey_group.guarantee_details(tx, key, exclude).items()}
    state = 'closed' if face['closed'] else 'pending' if not face['active'] else 'restricted' if reasons else 'open'
    return state, reasons, basis


def inspect(tx, d):
    key, scope = d['face'], d['scope']
    face = tx.get('face', key)
    if scope not in ('liner', 'drain') or type(d['ok']) is not bool:
        raise ValueError('验收范围或效力无效')
    if scope == 'drain':
        require(d['well'] == face['well'], 'wrong_drain_scope')
    evidence = tx.evidence(f'face:{key}:{scope}', d)
    tx.put('face', key, {**face, scope: {'ok': d['ok'], 'evidence': evidence, 'at': tx.at}})
    refresh_faces(tx, unit=face['unit'])


def activate(tx, d):
    key = d['face']
    face = tx.get('face', key)
    require(d.get('unit', face['unit']) == face['unit'], 'wrong_unit')
    if 'closed' in d:
        require(type(d['closed']) is bool, 'invalid_flag')
        face['closed'] = d['closed']
    tx.put('face', key, {**face, 'active': True})
    refresh_faces(tx, unit=face['unit'])
    result = tx.get('face', key)
    return {'object': key, 'state': result['state'], 'reasons': result['reasons']}


def admission(tx, key, face, category, volume, exclude=None):
    status, reasons, basis = decision(tx, key, face, exclude)
    require(status == 'open', 'face_unavailable', blockers=reasons, basis=basis)
    require(category in tx.get('unit', face['unit'])['categories'], 'wrong_category')
    remaining_volume = remaining(tx, key, exclude)
    if volume > remaining_volume:
        details = {'requested': str(volume), 'remaining': str(remaining_volume)}
        if survey_group.unit_has_open_group(tx, face['unit']):
            guarantee = survey_group.guarantee_details(tx, key, exclude)
            details['guarantee'] = {
                key: (str(value) if isinstance(value, Fraction) else value)
                for key, value in guarantee.items()}
        require(False, 'capacity_exceeded', **details)


def claim(tx, d):
    face = tx.get('face', d['face'])
    kind = d['kind']
    if kind not in ('unload', 'compact', 'cover'):
        raise ValueError('未知工种')
    volume = qty(d.get('volume', 0), kind == 'unload')
    require(kind == 'unload' or volume == 0, 'unexpected_commitment')
    resources = {identity(x) for x in d['channels']}
    require(resources and resources <= set(face['channels']), 'unknown_channel')
    identity(d['crew'])
    identity(d['equipment'])
    rules = tx.get('cell_rules', 'site', optional=True) or {'conflicts': []}
    for key, job in tx.all('job').items():
        if job['state'] != 'active':
            continue
        other = set(job['channels'])
        other_face = tx.get('face', job['face'])
        shared_area = job['face'] == d['face'] or set(face.get('exclusive', [])) & set(other_face.get('exclusive', []))
        crossing = any((a in resources and b in other) or (b in resources and a in other) for a, b in rules['conflicts'])
        require(not (job['equipment'] == d['equipment'] or resources & other or crossing or
                     shared_area and (kind != 'unload' or job['kind'] != 'unload')), 'resource_conflict', job=key)
    if kind == 'unload':
        admission(tx, d['face'], face, d['category'], volume)
    tx.put('job', d['id'], {**d, 'remaining': volume, 'state': 'active'}, new=True)
    refresh_faces(tx, unit=face['unit'])


def finish(tx, d):
    job = tx.get('job', d['id'])
    require(job['state'] == 'active', 'job_closed')
    state = d.get('state', 'finished')
    require(state in ('finished', 'cancelled', 'paused'), 'invalid_job_state')
    tx.put('job', d['id'], {**job, 'remaining': 0, 'state': state})
    refresh_faces(tx, unit=tx.get('face', job['face'])['unit'])
    return {'state': state}


def work(tx, d, kind):
    job = tx.get('job', d['job'])
    require(job['state'] == 'active' and job['face'] == d['face'] and job['kind'] == kind, 'wrong_job_scope')
    require(tx.at >= job['at'], 'physical_time_regression')
    tx.physical(('face', d['face']), ('job', d['job']))
    return tx.get('job', d['job']), tx.get('face', d['face'])


def unload(tx, d):
    volume, mass = qty(d['volume'], True), qty(d['mass'], True)
    job, face = work(tx, d, 'unload')
    require(d['category'] == job['category'], 'wrong_category')
    require(volume <= q(job['remaining']), 'commitment_exceeded')
    admission(tx, d['face'], face, d['category'], volume, d['job'])
    tx.put('batch', d['id'], {'face': d['face'], 'category': d['category'], 'mass': mass, 'loose': volume,
                              'received_mass': mass, 'received_volume': volume, 'receipt': d['receipt']}, new=True)
    tx.put('job', d['job'], {**job, 'remaining': q(job['remaining']) - volume})
    refresh_faces(tx, unit=face['unit'])


def compact(tx, d):
    from .geometry import compact
    return compact(tx, d)


def cover(tx, d):
    from .geometry import cover
    return cover(tx, d)


def damage(tx, d):
    from .geometry import damage
    return damage(tx, d)


def survey(tx, d):
    from .geometry import survey
    return survey(tx, d)


ACTIONS = {f.__name__: f for f in (configure, inspect, activate, claim, finish, unload, compact, cover, damage, survey)}
ACTIONS['group-survey'] = survey_group.submit
ACTIONS['group-supplement'] = survey_group.supplement
# 同义命令名，方便按「复测组」语义调用同一套办理逻辑
ACTIONS['survey-group'] = survey_group.submit
ACTIONS['survey-supplement'] = survey_group.supplement
RECEIPTS = {'unload', 'compact', 'cover', 'damage', 'survey'}
