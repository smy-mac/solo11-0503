"""井况、分支额度、实抽及修井复役。"""
from .store import identity, number, q, qty, require
from . import liquid
from .coupling import liquid_blocks
from .meter import meter_group, meter_settle


def configure(tx, d):
    for key, row in d.get('existing_layers', {}).items():
        bottom, top = number(row['bottom']), number(row['top'])
        require(bottom < top, 'invalid_layer')
        tx.put('existing_layer', key, {'bottom': bottom, 'top': top, 'geometry': 1, 'basis': identity(row['basis'])}, new=True)
    for key, row in d.get('flares', {}).items():
        tx.put('flare', key, {'capacity': qty(row['capacity'], True)}, new=True)
    for key, row in d.get('branches', {}).items():
        tx.get('flare', row['flare'])
        tx.put('branch', key, {'flare': row['flare'], 'capacity': qty(row['capacity'], True)}, new=True)
    for key, row in d.get('wells', {}).items():
        layer(tx, row['layer'])
        tx.get('branch', row['branch'])
        tx.get('well', row['sump'])
        if row.get('exception'):
            require(tx.get('position', row['exception'])['category'] == tx.get('position', 'well:' + row['sump'])['category'],
                    'liquid_category_mismatch')
        limits = {name: qty(row[name]) for name in ('margin_mm', 'oxygen_limit', 'oxygen_stop', 'liquid_stop',
                                                   'vacuum_min', 'vacuum_max', 'max_sl', 'limited_sl')}
        require(limits['oxygen_limit'] <= limits['oxygen_stop'] <= 1 and limits['vacuum_min'] <= limits['vacuum_max']
                and limits['limited_sl'] <= limits['max_sl'], 'invalid_gas_thresholds')
        tx.put('gas_well', key, {**row, **limits, 'repair_generation': 0, 'repair_required': False,
                                'mode': 'stopped', 'reasons': ['observation_missing']}, new=True)


def layer(tx, key):
    return tx.get('layer', key, optional=True) or tx.get('existing_layer', key)


def composition(d):
    values = {key: qty(d[key]) for key in ('methane', 'oxygen', 'other')}
    require(sum(values.values()) == 1, 'composition_sum')
    return values


def geometry_ok(tx, well, observation):
    current = layer(tx, well['layer'])
    low, high = q(observation['screen_low']), q(observation['screen_high'])
    mouth, depth = q(observation['mouth_mm']), q(observation['depth_mm'])
    margin = q(well['margin_mm'])
    return (mouth - depth <= low < high <= mouth and
            q(current['bottom']) + margin <= low < high <= q(current['top']) - margin)


def evaluate(tx, well, ignore_repair=False):
    obs = well.get('observation')
    if not obs:
        return 'stopped', ['observation_missing']
    reasons = []
    if not geometry_ok(tx, well, obs):
        reasons.append('screen_outside_layer')
    if well['repair_required'] and not ignore_repair:
        reasons.append('repair_required')
    oxygen, accumulated, vacuum = (q(obs[key]) for key in ('oxygen', 'liquid_mm', 'vacuum_pa'))
    if oxygen > q(well['oxygen_stop']):
        reasons.append('oxygen_stop')
    if accumulated > q(well['liquid_stop']):
        reasons.append('well_liquid_high')
    if not q(well['vacuum_min']) <= vacuum <= q(well['vacuum_max']):
        reasons.append('vacuum_outside_range')
    if reasons:
        return 'stopped', reasons
    if oxygen >= q(well['oxygen_limit']):
        return 'limited', ['air_intrusion']
    return 'available', []


def cancel(tx, well_id=None, flare=None, window=None):
    for key, grant in tx.all('grant').items():
        if (well_id is None or grant['well'] == well_id) and (flare is None or grant['flare'] == flare) and (window is None or grant['window'] == window) and q(grant['remaining']):
            tx.put('grant', key, {**grant, 'remaining': 0, 'state': 'closed'})


def update(tx, key, well):
    mode, reasons = evaluate(tx, well)
    if mode == 'stopped' or mode == 'limited' and well.get('mode') != 'limited':
        cancel(tx, well_id=key)
    tx.put('gas_well', key, {**well, 'mode': mode, 'reasons': reasons})
    return {'object': key, 'state': mode, 'reasons': reasons}


def geometry_changed(tx, keys):
    for key, well in tx.all('gas_well').items():
        if well['layer'] not in keys or not well.get('observation'):
            continue
        if geometry_ok(tx, well, well['observation']):
            well['validated_geometry'] = layer(tx, well['layer'])['geometry']
        else:
            well['repair_required'] = True
        update(tx, key, well)


def observe(tx, d):
    key = d['well']
    well = tx.get('gas_well', key)
    prior = well.get('observation')
    require(not prior or tx.at >= prior['at'], 'observation_stale')
    require(d['layer'] == well['layer'] and d['geometry'] == layer(tx, well['layer'])['geometry'], 'old_geometry')
    require(d.get('repair_generation', 0) == well['repair_generation'], 'old_repair_generation')
    obs = {**d, **composition(d), **{field: number(d[field]) for field in ('mouth_mm', 'screen_low', 'screen_high')},
           **{field: qty(d[field]) for field in ('depth_mm', 'vacuum_pa', 'liquid_mm')}, 'seq': tx.seq}
    if 'replaces' in d:
        require(prior and prior['evidence'] == d['replaces'] and prior['geometry'] == obs['geometry'], 'evidence_not_current')
    obs['evidence'] = identity(d.get('receipt', d['request']))
    tx.put('gas_observation', obs['evidence'], obs, new=True)
    return update(tx, key, {**well, 'observation': obs, 'validated_geometry': d['geometry']})


def group(tx, d):
    window = identity(d['window'])
    wells = tx.all('gas_well')
    branches = tx.all('branch')
    consumed = [row for row in tx.all('grant').values() if row['window'] == window]
    evaluations = {key: {'state': row['mode'], 'reasons': row['reasons']} for key, row in wells.items()}
    proposals = []
    for key, value in d['requests'].items():
        well = tx.get('gas_well', key)
        amount = qty(value)
        if not amount:
            continue
        branch = branches[well['branch']]
        max_amount = 0 if well['mode'] == 'stopped' else q(well['limited_sl'] if well['mode'] == 'limited' else well['max_sl'])
        used = sum(q(g['remaining']) + q(g['extracted']) for g in consumed if g['well'] == key)
        require(used + amount <= max_amount, 'well_capacity', object=key, wells=evaluations)
        proposals.append({'well': key, 'branch': well['branch'], 'flare': branch['flare'], 'window': window,
                          'remaining': amount, 'extracted': 0, 'group': d['id'], 'at': tx.at, 'state': 'active'})
    conflicts, allocation = [], {}
    all_grants = consumed + proposals
    for name, branch in branches.items():
        used = sum(q(g['remaining']) + q(g['extracted']) for g in all_grants if g['branch'] == name)
        capacity = q(branch['capacity'])
        members = [row['mode'] for row in wells.values() if row['branch'] == name]
        mode = 'available' if 'available' in members else 'limited' if 'limited' in members else 'stopped'
        allocation[name] = {'allocated': str(used), 'capacity': str(capacity), 'state': mode,
                            'reasons': ['branch_capacity'] if used > capacity else []}
        if used > capacity:
            conflicts.append(name)
    flares = tx.all('flare')
    flare_conflicts = [name for name, a in flares.items() if sum(q(g['remaining']) + q(g['extracted']) for g in all_grants if g['flare'] == name) > q(a['capacity'])]
    require(not conflicts and not flare_conflicts, 'gas_throughput', branches=conflicts, flares=flare_conflicts, wells=evaluations, allocation=allocation)
    tx.put('gas_group', d['id'], {'window': window, 'wells': evaluations, 'branches': allocation}, new=True)
    for row in proposals:
        tx.put('grant', d['id'] + ':' + row['well'], row, new=True)
    return {'wells': evaluations, 'branches': allocation}


def extract(tx, d):
    key = d['well']
    well = tx.get('gas_well', key)
    grant_id = d['group'] + ':' + key
    grant = tx.get('grant', grant_id)
    amount, water = qty(d['sl'], True), qty(d['condensate_liters'])
    values = composition(d)
    accumulated = qty(d['liquid_mm'])
    require(well['mode'] != 'stopped' and grant['window'] == d['window'] and amount <= q(grant['remaining']), 'extraction_unauthorized')
    require(tx.at >= grant['at'], 'physical_time_regression')
    tx.physical(('gas_well', key))
    well = tx.get('gas_well', key)
    origin = 'condensate:' + d['receipt']
    place = liquid.inflow(tx, well['sump'], water, origin, well.get('exception')) if water else None
    tx.fault('after_condensate')
    tx.put('gas_share', d['receipt'], {**d, **values, 'sl': amount, 'remaining': amount, 'burned': 0,
                                      'unburned': 0, 'flare': grant['flare'], 'branch': grant['branch'],
                                      'condensate_position': place}, new=True)
    remaining = q(grant['remaining']) - amount
    tx.put('grant', grant_id, {**grant, 'remaining': remaining, 'extracted': q(grant['extracted']) + amount,
                              'state': 'active' if remaining else 'finished'})
    obs = {**well['observation'], **values, 'liquid_mm': accumulated}
    before = well['mode']
    result = update(tx, key, {**well, 'observation': obs})
    if result['state'] == 'stopped' or result['state'] == 'limited' and before != 'limited':
        cancel(tx, well_id=key)
    liquid.refresh(tx, 'well:' + well['sump'])
    return result


def repair(tx, d):
    key = d['well']
    well = tx.get('gas_well', key)
    require(well['repair_required'] or well['mode'] == 'stopped', 'repair_not_required')
    low, high = number(d['screen_low']), number(d['screen_high'])
    require(low < high, 'invalid_screen')
    water = qty(d['condensate_liters'])
    tx.physical(('gas_well', key))
    well = tx.get('gas_well', key)
    generation = well['repair_generation'] + 1
    origin = 'repair:' + d['receipt']
    place = liquid.inflow(tx, well['sump'], water, origin, well.get('exception')) if water else None
    tx.fault('after_condensate')
    tx.put('repair', d['receipt'], {**d, 'generation': generation, 'position': place, 'origin': origin,
                                   'seq': tx.seq, 'screen_low': low, 'screen_high': high}, new=True)
    result = update(tx, key, {**well, 'repair_required': True, 'repair_generation': generation, 'repair': d['receipt']})
    liquid.refresh(tx, 'well:' + well['sump'])
    return result


def restore(tx, d):
    key = d['well']
    well = tx.get('gas_well', key)
    require(well['repair_required'] and well.get('repair') == d['repair'], 'repair_not_current')
    order = tx.get('repair', d['repair'])
    obs = well.get('observation')
    current = layer(tx, well['layer'])
    require(obs and obs['repair_generation'] == order['generation'] and obs['geometry'] == current['geometry']
            and (q(obs['screen_low']), q(obs['screen_high'])) == (q(order['screen_low']), q(order['screen_high']))
            and obs['seq'] > order['seq'] and obs['at'] >= order['at'], 'repair_observation_missing')
    sump = tx.get('well', well['sump'])
    staged = tx.get('pending_liquid', order['origin'], optional=True)
    require(not staged or q(staged['remaining']) == 0, 'condensate_uncollected')
    sample = sump.get('sample')
    require(sample and sample['seq'] > order['seq'] and sample['at'] >= order['at'], 'repair_head_sample_missing')
    blockers = liquid_blocks(sump, recovery=True)
    require(not blockers, 'repair_sump_unavailable', blockers=blockers)
    mode, reasons = evaluate(tx, well, ignore_repair=True)
    require(mode != 'stopped', 'repair_well_unavailable', blockers=reasons)
    return update(tx, key, {**well, 'repair_required': False, 'restored_repair': d['repair']})


from .flare import flare_receipt

ACTIONS = {f.__name__.replace('_', '-'): f for f in
           (configure, observe, group, extract, repair, restore, flare_receipt,
            meter_group, meter_settle)}
RECEIPTS = {'extract', 'repair', 'flare-receipt'}
