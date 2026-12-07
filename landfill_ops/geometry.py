"""可追溯的堆层、覆盖历史与测量证据。"""
from .store import number, q, qty, require
from .coupling import refresh_faces
from . import cell
from . import survey_group


def layers(tx, face):
    return sorted(((key, row) for key, row in tx.all('layer').items() if row['face'] == face), key=lambda item: item[1]['order'])


def coverage(tx, face_id, state, key, replaces=None):
    face = tx.get('face', face_id)
    if replaces:
        old = tx.get('coverage', replaces)
        require(old['face'] == face_id and not old.get('superseded'), 'evidence_not_current')
        tx.put('coverage', replaces, {**old, 'superseded': key})
    tx.put('coverage', key, {'face': face_id, 'state': state, 'at': tx.at, 'seq': tx.seq, 'replaces': replaces}, new=True)
    history = coverage_history(tx, face_id)
    tx.put('face', face_id, {**face, 'coverage': history[-1]['state']})
    from .liquid import flag_rain_changes
    flag_rain_changes(tx, face_id)


def coverage_history(tx, face_id):
    rows = [value for value in tx.all('coverage').values() if value['face'] == face_id and not value.get('superseded')]
    return sorted(rows, key=lambda row: (row['at'], row['seq']))


def compact(tx, d):
    loose, mass, volume = (qty(d[key], True) for key in ('loose', 'mass', 'volume'))
    _, face = cell.work(tx, d, 'compact')
    pending_groups = survey_group.open_groups_for_face(tx, d['face'])
    require(not pending_groups, 'survey_group_pending',
            group=pending_groups[0]['id'] if pending_groups else None)
    batch = tx.get('batch', d['batch'])
    require(batch['face'] == d['face'], 'batch_wrong_face')
    require(loose <= q(batch['loose']) and mass <= q(batch['mass']), 'batch_spent')
    require(mass * q(batch['received_volume']) == loose * q(batch['received_mass']), 'batch_share_mismatch')
    require(not face.get('survey_issue'), 'geometry_pending')
    old = layers(tx, d['face'])
    layer = tx.get('layer', d['layer'], optional=True)
    if layer:
        require(old and old[-1][0] == d['layer'] and face['coverage'] == 'bare', 'layer_unavailable')
        before = q(layer['top'])
    else:
        before = q(old[-1][1]['top']) if old else q(face['base_mm'])
        layer = {'face': d['face'], 'order': len(old), 'bottom': before, 'mass': 0, 'geometry': 0}
    require(volume <= loose + cell.remaining(tx, d['face']), 'capacity_exceeded')
    tx.put('batch', d['batch'], {**batch, 'mass': q(batch['mass']) - mass, 'loose': q(batch['loose']) - loose})
    tx.put('layer', d['layer'], {**layer, 'top': before + volume * 1000 / q(face['area']),
                               'mass': q(layer['mass']) + mass, 'geometry': layer['geometry'] + 1})
    tx.put('compaction', d['receipt'], {**d, 'mass': mass, 'volume': volume, 'loose': loose, 'seq': tx.seq}, new=True)
    if layer['geometry'] == 0:
        coverage(tx, d['face'], 'bare', d['receipt'])
    from .gas import geometry_changed
    geometry_changed(tx, [d['layer']])
    refresh_faces(tx, unit=face['unit'])


def cover(tx, d):
    volume, mass = qty(d['volume'], True), qty(d['mass'], True)
    if d.get('replaces'):
        require(tx.get('coverage', d['replaces'])['face'] == d['face'], 'evidence_not_current')
        require(tx.get('cover', d['replaces'])['layer'] == d['layer'], 'wrong_layer')
        coverage(tx, d['face'], 'covered', d['receipt'], d['replaces'])
        return
    _, face = cell.work(tx, d, 'cover')
    require(not face.get('survey_issue'), 'geometry_pending')
    old = layers(tx, d['face'])
    require(old and old[-1][0] == d['layer'], 'wrong_layer')
    require(volume <= cell.remaining(tx, d['face']), 'capacity_exceeded')
    tx.put('cover', d['receipt'], {**d, 'volume': volume, 'mass': mass, 'thickness_mm': volume * 1000 / q(face['area'])}, new=True)
    coverage(tx, d['face'], 'covered', d['receipt'])
    refresh_faces(tx, unit=face['unit'])


def damage(tx, d):
    face = tx.get('face', d['face'])
    require(face['coverage'] == 'covered' or d.get('replaces'), 'cover_missing')
    coverage(tx, d['face'], 'damaged', d['receipt'], d.get('replaces'))


def survey(tx, d):
    # 带控制点误差区间的复测申报是成组复测，交由组约束求解办理；
    # 不带 errors 的仍是原有的逐层确定边界确值复测。
    if isinstance(d.get('errors'), dict):
        return survey_group.submit(tx, d)
    key = d['face']
    face = tx.get('face', key)
    if d.get('bounds'):
        busy = survey_group.find_open_group_for_layers(tx, [row['layer'] for row in d['bounds']])
        require(busy is None, 'survey_group_pending', group=busy)
    prior = layers(tx, key)
    bounds = [(row['layer'], number(row['bottom']), number(row['top'])) for row in d['bounds']]
    evidence = tx.evidence(f'survey:{key}', d)
    valid = bool(bounds) and [row[0] for row in bounds] == [i for i, _ in prior]
    valid = valid and all(top > bottom for _, bottom, top in bounds)
    valid = valid and all(a[2] == b[1] for a,b in zip(bounds, bounds[1:]))
    valid = valid and (not face.get('physical_at') or tx.at >= face['physical_at'])
    if not valid:
        tx.put('face', key, {**face, 'survey_issue': evidence})
        refresh_faces(tx, unit=face['unit'])
        return {'state': 'pending', 'reasons': ['survey_scope_or_bounds']}
    changed = []
    for (layer_id, bottom, top), (_, row) in zip(bounds, prior):
        if (bottom, top) != (q(row['bottom']), q(row['top'])):
            tx.put('layer', layer_id, {**row, 'bottom': bottom, 'top': top, 'geometry': row['geometry'] + 1, 'survey': evidence})
            changed.append(layer_id)
    unit = tx.get('unit', face['unit'])
    total = sum(cell.usage(tx, i, False) for i, f in tx.all('face').items() if f['unit'] == face['unit'])
    exceeded = cell.usage(tx, key, False) > q(face['capacity']) or total > q(unit['capacity'])
    tx.put('survey_geometry', evidence, {'bounds': [[i, str(b), str(t)] for i,b,t in bounds], 'face': key, 'seq': tx.seq}, new=True)
    tx.put('face', key, {**face, 'survey_issue': evidence if exceeded else None, 'physical_at': max(tx.at, face.get('physical_at', ''))})
    from .gas import geometry_changed
    geometry_changed(tx, changed)
    refresh_faces(tx, unit=face['unit'])
    if exceeded:
        return {'state': 'pending', 'reasons': ['survey_over_capacity']}
