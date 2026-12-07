"""双截止查询与独立分录复核。"""
from collections import defaultdict
from fractions import Fraction
import json

from .store import q, utc

GROUPS = {
    'cell': 'unit face job batch layer compaction cover coverage survey_geometry survey_group cell_rules well evidence',
    'liquid': 'well pool pump pump_plan position opening head_sample pending_liquid shift rain rain_difference truck facility trip signature trip_difference face',
    'gas': 'gas_well gas_observation existing_layer layer branch flare gas_group grant gas_share flare_window flare_receipt flare_difference repair well',
}


def cutoff(at, seq):
    return utc(at) if at else '9999', seq if seq is not None else 2**63 - 1


def snapshot(db, at=None, seq=None):
    at, seq = cutoff(at, seq)
    result = {}
    prior = {}
    changes = db.execute('''SELECT x.*, c.at FROM changes x JOIN commands c USING(seq)
                            WHERE c.seq<=? ORDER BY c.seq''', (seq,))
    for row in changes:
        kind, key = row['kind'], row['id']
        data = json.loads(row['data'])
        previous = prior.get((kind, key), {})
        prior[kind, key] = data
        if row['at'] > at:
            continue
        objects = result.setdefault(kind, {})
        if key not in objects and previous:
            continue
        current = objects.setdefault(key, {})
        for name in previous.keys() - data.keys():
            current.pop(name, None)
        current.update({name: value for name, value in data.items() if name not in previous or value != previous[name]})
        current['_version'] = row['version']
    return result


def show(db, group, at=None, seq=None, key=None):
    rows = snapshot(db, at, seq)
    result = {kind: rows.get(kind, {}) for kind in GROUPS[group].split()}
    if key:
        matches = {kind: values[key] for kind, values in result.items() if key in values}
        dependencies = {}
        for row in matches.values():
            for field in ('face','unit','well','sump','pool','truck','branch','flare','layer','repair','facility','pump'):
                target = row.get(field)
                if isinstance(target, str):
                    for kind, mapping in result.items():
                        if target in mapping:
                            dependencies.setdefault(kind, {})[target] = mapping[target]
        return {'objects': matches, 'dependencies': dependencies}
    return result


def audit(db, at=None, seq=None):
    state = snapshot(db, at, seq)
    at, seq = cutoff(at, seq)
    events = [dict(row) for row in db.execute('SELECT * FROM commands WHERE at<=? AND seq<=? ORDER BY seq', (at, seq))]
    for row in events:
        row['payload'] = json.loads(row['payload'])
        row['result'] = json.loads(row['result'])
    postings = [dict(row) for row in db.execute('''SELECT p.* FROM postings p JOIN commands c USING(seq)
                   WHERE c.at<=? AND c.seq<=? ORDER BY p.seq,p.line''', (at, seq))]
    liters = defaultdict(Fraction)
    origins = defaultdict(lambda: defaultdict(Fraction))
    for row in postings:
        amount = q(row['liters'])
        if row['source']:
            liters[row['source']] -= amount
            origins[row['source']][row['origin']] -= amount
        liters[row['target']] += amount
        origins[row['target']][row['origin']] += amount
    differences = []
    for key, place in state.get('position', {}).items():
        if q(place['liters']) != liters[key] or any(q(place['lots'].get(o, 0)) != origins[key][o] for o in place['lots'].keys() | origins[key].keys()):
            differences.append({'position': key, 'reason': 'liquid_balance'})
    compacted = defaultdict(Fraction)
    loose_used = defaultdict(Fraction)
    mass_used = defaultdict(Fraction)
    for item in state.get('compaction', {}).values():
        compacted[item['layer']] += q(item['mass'])
        loose_used[item['batch']] += q(item['loose'])
        mass_used[item['batch']] += q(item['mass'])
    reconstructed = {}
    geometry_facts = [(item['seq'], 'compact', item) for item in state.get('compaction', {}).values()]
    geometry_facts.extend((item['seq'], 'survey', item) for item in state.get('survey_geometry', {}).values())
    tops = {}
    for _, operation, item in sorted(geometry_facts, key=lambda event: event[0]):
        face_id = item['face']
        face = state['face'][face_id]
        if operation == 'compact':
            key = item['layer']
            base = tops.get(face_id, q(face['base_mm']))
            bottom, top = reconstructed.get(key, (base, base))
            top += q(item['volume']) * 1000 / q(face['area'])
            reconstructed[key] = (bottom, top)
            tops[face_id] = top
        else:
            for key, bottom, top in item['bounds']:
                reconstructed[key] = (q(bottom), q(top))
                tops[face_id] = q(top)
    faces = {}
    for key, face in state.get('face', {}).items():
        layers = {i: layer for i, layer in state.get('layer', {}).items() if layer['face'] == key}
        batches = {i: batch for i, batch in state.get('batch', {}).items() if batch['face'] == key}
        volumes = {i: (top - bottom) * q(face['area']) / 1000 for i, (bottom, top) in reconstructed.items() if i in layers}
        for i, layer in layers.items():
            if reconstructed.get(i) != (q(layer['bottom']), q(layer['top'])):
                differences.append({'layer': i, 'reason': 'layer_geometry'})
            if q(layer['mass']) != compacted[i]:
                differences.append({'layer': i, 'reason': 'layer_mass'})
        for i, batch in batches.items():
            if q(batch['received_mass']) - mass_used[i] != q(batch['mass']) or q(batch['received_volume']) - loose_used[i] != q(batch['loose']):
                differences.append({'batch': i, 'reason': 'batch_balance'})
        loose = sum(q(b['received_volume']) - loose_used[i] for i, b in batches.items())
        cover = sum(q(c['volume']) for c in state.get('cover', {}).values() if c['face'] == key)
        jobs = {i: j['remaining'] for i, j in state.get('job', {}).items() if j['face'] == key and j['state'] == 'active'}
        faces[key] = {'received_kg': str(sum(q(b['received_mass']) for b in batches.values())),
                      'occupied_m3': str(loose + cover + sum(volumes.values())), 'loose_m3': str(loose),
                      'cover_m3': str(cover), 'layers_m3': {i: str(v) for i, v in volumes.items()},
                      'commitments_m3': jobs, 'state': face['state'], 'reasons': face['reasons'], 'basis': face['basis']}
    windows = defaultdict(lambda: defaultdict(Fraction))
    wells = defaultdict(lambda: defaultdict(Fraction))
    burned, unburned = defaultdict(Fraction), defaultdict(Fraction)
    for row in state.get('flare_receipt', {}).values():
        if row['state'] != 'pending' and row['kind'] in ('burn', 'unburned'):
            totals = burned if row['kind'] == 'burn' else unburned
            totals[row['share']] += q(row['sl'])
    for key, share in state.get('gas_share', {}).items():
        row = {'extracted': q(share['sl']), 'burned': burned[key], 'unburned': unburned[key],
               'pending': q(share['sl']) - burned[key] - unburned[key]}
        if row['pending'] != q(share['remaining']) or row['pending'] < 0:
            differences.append({'share': key, 'reason': 'gas_balance'})
        for field, value in row.items():
            windows[share['flare'] + ':' + share['window']][field] += value
            wells[share['well'] + ':' + share['window']][field] += value
    branch_occupancy = {}
    for key, grant in state.get('grant', {}).items():
        bk = grant['branch'] + ':' + grant['window']
        slot = branch_occupancy.setdefault(bk, {
            'branch': grant['branch'], 'window': grant['window'],
            'capacity_sl': state.get('branch', {}).get(grant['branch'], {}).get('capacity'),
            'occupied_sl': '0', 'extracted_sl': '0', 'unused_reserved_sl': '0',
            'closed_unused_sl': '0', 'grants': []})
        remaining, extracted = q(grant['remaining']), q(grant['extracted'])
        slot['occupied_sl'] = str(q(slot['occupied_sl']) + remaining + extracted)
        slot['extracted_sl'] = str(q(slot['extracted_sl']) + extracted)
        well_row = state.get('gas_well', {}).get(grant['well'], {})
        grant_view = {'grant': key, 'well': grant['well'], 'remaining_sl': str(remaining),
                      'extracted_sl': str(extracted), 'state': grant.get('state'),
                      'well_mode': well_row.get('mode'), 'well_reasons': well_row.get('reasons', [])}
        slot['grants'].append(grant_view)
        if grant.get('state') == 'active' and remaining:
            slot['unused_reserved_sl'] = str(q(slot['unused_reserved_sl']) + remaining)
        elif grant.get('state') == 'closed':
            slot['closed_unused_sl'] = str(q(slot['closed_unused_sl']) + remaining)
    for slot in branch_occupancy.values():
        slot['grants'].sort(key=lambda row: row['grant'])
    return {'consistent': not differences, 'differences': differences, 'faces': faces,
            'liquid_liters': {key: str(liters[key]) for key in state.get('position', {})},
            'liquid_origins': {key: {k: str(v) for k,v in vals.items()} for key, vals in origins.items()},
            'gas_windows_sl': {key: {k: str(v) for k,v in row.items()} for key,row in windows.items()},
            'gas_wells_sl': {key: {k: str(v) for k,v in row.items()} for key,row in wells.items()},
            'branch_occupancy_sl': branch_occupancy,
            'gas_commitments': state.get('grant', {}), 'pump_commitments': state.get('pump_plan', {}),
            'haul_commitments': state.get('trip', {}), 'postings': postings,
            'survey_groups': state.get('survey_group', {}),
            'pending': {k: state.get(k, {}) for k in ('pending_liquid', 'rain_difference', 'trip_difference', 'flare_difference')},
            'commands': events}
