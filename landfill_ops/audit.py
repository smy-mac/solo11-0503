"""双截止查询与独立分录复核。"""
from collections import defaultdict
from fractions import Fraction
import json

from .store import q, utc

GROUPS = {
    'cell': 'unit face job batch layer compaction cover coverage survey_geometry cell_rules well evidence',
    'liquid': 'well pool pump pump_plan position opening head_sample pending_liquid shift rain rain_difference truck facility trip signature trip_difference face',
    'gas': 'gas_well gas_observation existing_layer layer branch flare gas_group grant gas_share flare_window flare_receipt flare_difference repair well meter_group meter_reading',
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
    # 总表读数组，以及结清时冻结到份额上的逐来源销账。
    meter_groups = state.get('meter_group', {})
    meter_readings = state.get('meter_reading', {})
    frozen_by_share = defaultdict(Fraction)
    meter_window = defaultdict(lambda: {'burned_meter': Fraction(0), 'frozen_meter': Fraction(0)})
    for group in meter_groups.values():
        wkey = group['flare'] + ':' + group['window']
        meter_window[wkey]['burned_meter'] += q(group.get('total', 0))
        settlement = group.get('settlement')
        if settlement:
            for lines in settlement['lines'].values():
                for line in lines:
                    frozen_by_share[line['share']] += q(line['sl'])
                    meter_window[wkey]['frozen_meter'] += q(line['sl'])
    share_window = {sid: share['flare'] + ':' + share['window']
                    for sid, share in state.get('gas_share', {}).items()}
    for key, share in state.get('gas_share', {}).items():
        frozen = frozen_by_share[key]
        row = {'extracted': q(share['sl']),
               'burned': burned[key] + frozen,
               'unburned': unburned[key],
               'pending': q(share['sl']) - burned[key] - unburned[key] - frozen}
        if row['pending'] != q(share['remaining']) or row['pending'] < 0:
            differences.append({'share': key, 'reason': 'gas_balance'})
        for field, value in row.items():
            windows[share_window[key]][field] += value
            wells[share['well'] + ':' + share['window']][field] += value

    # 窗口守恒：实际抽采 = 总表已燃 + 具名已燃 + 具名未燃 + 待核；
    # 待核等于份额账面余额减去尚未冻结归属的总表量。
    gas_meter_windows = {}
    for wkey, mw in sorted(meter_window.items()):
        ext = sum((q(s['sl']) for sid, s in state.get('gas_share', {}).items()
                   if share_window.get(sid) == wkey), Fraction(0))
        named_burn = sum((amt for sid, amt in burned.items()
                          if share_window.get(sid) == wkey), Fraction(0))
        named_unburn = sum((amt for sid, amt in unburned.items()
                            if share_window.get(sid) == wkey), Fraction(0))
        share_pending = sum((q(s['remaining']) for sid, s in state.get('gas_share', {}).items()
                             if share_window.get(sid) == wkey), Fraction(0))
        bm, fm = mw['burned_meter'], mw['frozen_meter']
        unfrozen = bm - fm
        outstanding = ext - named_burn - bm - named_unburn
        if outstanding < 0 or outstanding != share_pending - unfrozen or fm > bm:
            differences.append({'meter_window': wkey, 'reason': 'meter_window_balance',
                                'extracted': str(ext), 'meter_burned': str(bm),
                                'named_burned': str(named_burn), 'unburned': str(named_unburn),
                                'outstanding': str(outstanding), 'share_pending': str(share_pending),
                                'unfrozen_meter': str(unfrozen)})
        gas_meter_windows[wkey] = {'extracted': ext, 'burned_named': named_burn,
                                   'unburned_named': named_unburn, 'burned_meter': bm,
                                   'frozen_meter': fm, 'unfrozen_meter': unfrozen,
                                   'share_pending': share_pending, 'outstanding': outstanding}

    # 未冻结归属的只读试算（不是逐井实测、不落账），与已冻结销账分列。
    from .meter import max_flow_feasible
    trial_by_window = {}
    open_by_window = defaultdict(list)
    for gid, group in meter_groups.items():
        if group.get('state') != 'settled':
            open_by_window[group['flare'] + ':' + group['window']].append(group)
    for wkey, groups in open_by_window.items():
        demands = []
        for group in groups:
            for rid in group['readings']:
                reading = meter_readings.get(rid, {})
                demands.append((rid, q(reading.get('sl', 0)), list(reading.get('candidates', []))))
        caps = {sid: q(s['remaining']) for sid, s in state.get('gas_share', {}).items()
                if share_window.get(sid) == wkey}
        ok, assignment = max_flow_feasible(demands, caps)
        trial_by_window[wkey] = (ok, assignment)
        if not ok:
            differences.append({'meter_window': wkey, 'reason': 'meter_attribution_infeasible'})

    gas_meter_groups = []
    for gid, group in sorted(meter_groups.items()):
        wkey = group['flare'] + ':' + group['window']
        settlement = group.get('settlement') or {}
        frozen_lines = settlement.get('lines', {})
        trial_ok, trial_assignment = trial_by_window.get(wkey, (None, {}))
        readings_view = []
        for rid in group['readings']:
            reading = meter_readings.get(rid, {})
            frozen_allocation = ([{'share': line['share'], 'sl': str(q(line['sl']))}
                                   for line in frozen_lines.get(rid, [])]
                                 if frozen_lines else None)
            trial_allocation = None
            if group.get('state') != 'settled' and trial_ok:
                trial_allocation = [{'share': sid, 'sl': str(amount)}
                                    for sid, amount in sorted(trial_assignment.get(rid, {}).items())
                                    if amount > 0]
            readings_view.append({
                'receipt': rid, 'at': reading.get('at'), 'interval': reading.get('interval'),
                'sl': str(q(reading.get('sl', 0))), 'candidates': reading.get('candidates', []),
                'frozen_allocation': frozen_allocation,
                'trial_allocation': trial_allocation,
                'trial_feasible': trial_ok if group.get('state') != 'settled' else None,
            })
        gas_meter_groups.append({
            'id': gid, 'flare': group['flare'], 'window': group['window'],
            'state': group.get('state'), 'total': str(q(group.get('total', 0))),
            'seq': group.get('seq'), 'settlement_seq': settlement.get('seq'),
            'settlement_mode': settlement.get('mode'), 'readings': readings_view,
        })
    return {'consistent': not differences, 'differences': differences, 'faces': faces,
            'liquid_liters': {key: str(liters[key]) for key in state.get('position', {})},
            'liquid_origins': {key: {k: str(v) for k,v in vals.items()} for key, vals in origins.items()},
            'gas_windows_sl': {key: {k: str(v) for k,v in row.items()} for key,row in windows.items()},
            'gas_wells_sl': {key: {k: str(v) for k,v in row.items()} for key,row in wells.items()},
            'gas_meter_windows_sl': {key: {k: str(v) for k, v in row.items()}
                                     for key, row in gas_meter_windows.items()},
            'gas_meter_groups': gas_meter_groups,
            'gas_commitments': state.get('grant', {}), 'pump_commitments': state.get('pump_plan', {}),
            'haul_commitments': state.get('trip', {}), 'postings': postings,
            'pending': {k: state.get(k, {}) for k in ('pending_liquid', 'rain_difference', 'trip_difference', 'flare_difference')},
            'commands': events}
