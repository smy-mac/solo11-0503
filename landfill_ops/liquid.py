"""水量来源、集液、液头复测与泵工次。"""
from .store import identity, number, q, qty, require, utc
from .coupling import head, well_changed


def position(tx, key, category, capacity=None):
    identity(category)
    tx.put('position', key, {'category': category, 'capacity': None if capacity is None else qty(capacity, True),
                             'liters': 0, 'lots': {}}, new=True)


def move(tx, source, target, amount, origin=None):
    require(amount > 0 and source != target, 'invalid_transfer')
    dest = tx.get('position', target)
    require(dest['capacity'] is None or q(dest['liters']) + amount <= q(dest['capacity']), 'destination_full', object=target)
    tx.physical(('position', target))
    dest = tx.get('position', target)
    parts = {}
    if source is None:
        parts[identity(origin)] = amount
    else:
        src = tx.get('position', source)
        require(src['category'] == dest['category'], 'liquid_category_mismatch')
        require(amount <= q(src['liters']), 'insufficient_liquid', object=source)
        tx.physical(('position', source))
        src = tx.get('position', source)
        rest = amount
        for name, balance in src['lots'].items():
            if origin is not None and name != origin:
                continue
            used = min(rest, q(balance))
            if used:
                parts[name] = used
                src['lots'][name] = str(q(balance) - used)
                rest -= used
        require(rest == 0, 'origin_not_at_position', origin=origin)
        tx.put('position', source, {**src, 'liters': q(src['liters']) - amount})
    for name, used in parts.items():
        dest['lots'][name] = str(q(dest['lots'].get(name, 0)) + used)
        tx.line += 1
        tx.db.execute('INSERT INTO postings VALUES(?,?,?,?,?,?)', (tx.seq, tx.line, name, source, target, str(used)))
    tx.put('position', target, {**dest, 'liters': q(dest['liters']) + amount})
    for key in (source, target):
        if key and key.startswith('well:'):
            well_id = key.split(':', 1)[1]
            well = tx.get('well', well_id)
            well.update(liters=tx.get('position', key)['liters'], balance_seq=tx.seq, balance_at=tx.at)
            well_changed(tx, well_id, well, recompute=False)


def refresh(tx, *positions):
    from .coupling import refresh_faces
    for place in positions:
        if place.startswith('well:'):
            refresh_faces(tx, well=place.split(':', 1)[1])


def configure(tx, d):
    for key, row in d.get('wells', {}).items():
        limit, recover, tolerance = (qty(row[field]) for field in ('limit_mm', 'recover_mm', 'tolerance_mm'))
        require(recover <= limit, 'invalid_recovery_line')
        tx.put('well', key, {**row, 'limit_mm': limit, 'recover_mm': recover, 'tolerance_mm': tolerance,
                             'zero_mm': number(row['zero_mm']), 'mm_per_l': qty(row['mm_per_l'], True),
                             'liters': 0, 'generation': 1, 'balance_seq': tx.seq, 'balance_at': tx.at,
                             'drain_ok': row.get('drain_ok') is True, 'locked': False, 'pending': []}, new=True)
        opening(tx, 'well', key, row)
    for key, row in d.get('pools', {}).items():
        tx.put('pool', key, {'category': row['category']}, new=True)
        opening(tx, 'pool', key, row)
    for key in d.get('pumps', []):
        tx.put('pump', key, {'generation': 1, 'available': True}, new=True)
    for key, row in d.get('trucks', {}).items():
        position(tx, 'truck:' + key, row['category'], row['capacity'])
        tx.put('truck', key, {'trip': None}, new=True)
    for key, row in d.get('facilities', {}).items():
        position(tx, 'facility:' + key, row['category'], row.get('capacity'))
        position(tx, 'treated:' + key, row['category'])
        tx.put('facility', key, {'qualified': row.get('qualified') is True, 'category': row['category']}, new=True)
    for key, value in d.get('exceptions', {}).items():
        position(tx, 'exception:' + key, value)


def opening(tx, kind, key, row):
    place = f'{kind}:{key}'
    position(tx, place, row['category'], row.get('capacity'))
    if 'opening' in row:
        amount = qty(row['opening']['liters'])
        origin = identity(row['opening']['origin'])
        tx.put('opening', origin, {'position': place, 'liters': amount}, new=True)
        if amount:
            move(tx, None, place, amount, origin)


def inspect(tx, d):
    key = d['well']
    well = tx.get('well', key)
    mm = number(d['mm'])
    require(d['generation'] == well['generation'], 'old_drain_generation')
    require(d['balance_seq'] == well['balance_seq'] and tx.at >= well['balance_at'], 'stale_head_sample')
    evidence = identity(d.get('receipt', d['request']))
    if d.get('replaces'):
        require(well.get('sample', {}).get('evidence') == d['replaces'], 'evidence_not_current')
    previous = well.get('sample')
    require(not previous or tx.at >= previous['at'] or previous['balance_seq'] != well['balance_seq'], 'stale_head_sample')
    tx.put('head_sample', evidence, {**d, 'mm': mm, 'seq': tx.seq}, new=True)
    well['sample'] = {'mm': mm, 'generation': d['generation'], 'balance_seq': d['balance_seq'],
                      'evidence': evidence, 'at': tx.at, 'seq': tx.seq}
    well_changed(tx, key, well)
    from .coupling import liquid_blocks
    blockers = liquid_blocks(tx.get('well', key))
    return {'object': key, 'state': 'pending' if blockers else 'verified', 'reasons': blockers}


def drain_fault(tx, d):
    key = d['well']
    well = tx.get('well', key)
    well_changed(tx, key, {**well, 'generation': well['generation'] + 1, 'drain_ok': False, 'drain_fault_at': tx.at})


def drain_test(tx, d):
    key = d['well']
    well = tx.get('well', key)
    require(d['generation'] == well['generation'], 'old_drain_generation')
    require(d['passed'] is True and tx.at >= well.get('drain_fault_at', ''), 'drain_test_failed')
    well_changed(tx, key, {**well, 'drain_ok': True, 'drain_test': d['receipt']})


def pending(tx, well_id, marker, add):
    well = tx.get('well', well_id)
    markers = set(well['pending'])
    markers.add(marker) if add else markers.discard(marker)
    well_changed(tx, well_id, {**well, 'pending': sorted(markers)}, recompute=False)


def inflow(tx, well_id, amount, origin, exception=None):
    well = tx.get('well', well_id)
    target = 'well:' + well_id
    if not amount:
        return target
    place = tx.get('position', target)
    if not well['drain_ok'] or place['capacity'] is not None and q(place['liters']) + amount > q(place['capacity']):
        require(exception is not None, 'exception_location_required')
        target = exception
        require(tx.get('position', target)['category'] == place['category'], 'liquid_category_mismatch')
        pending(tx, well_id, origin, True)
        staged = tx.get('pending_liquid', origin, optional=True)
        require(not staged or staged['source'] == target, 'origin_exception_conflict')
        tx.put('pending_liquid', origin, {'source': target, 'well': well_id, 'remaining': amount + q(staged['remaining'] if staged else 0)})
    if amount:
        move(tx, None, target, amount, origin)
    return target


def collect(tx, d):
    origin = d['origin']
    item = tx.get('pending_liquid', origin)
    key = item['well']
    require(d.get('well', key) == key and tx.get('well', key)['drain_ok'], 'drain_unavailable')
    amount = qty(d['liters'], True)
    require(amount <= q(item['remaining']), 'pending_liquid_exceeded')
    target = 'well:' + key
    move(tx, item['source'], target, amount, origin)
    remaining = q(item['remaining']) - amount
    tx.put('pending_liquid', origin, {**item, 'remaining': remaining})
    if not remaining:
        if origin.startswith('rain:'):
            rain_id = origin.split(':', 1)[1]
            rain = tx.get('rain', rain_id, optional=True)
            if rain:
                tx.put('rain', rain_id, {**rain, 'position': target})
                diff = tx.get('rain_difference', rain_id, optional=True)
                if diff and diff['state'] == 'pending':
                    tx.put('rain_difference', rain_id, {**diff, 'position': target})
        pending(tx, key, origin, False)
    refresh(tx, target)


def rain_amount(tx, face, segment):
    from .geometry import coverage_history
    history = coverage_history(tx, segment['face'])
    start, end = utc(segment['start']), utc(segment['end'])
    if start >= end:
        raise ValueError('雨段起止无效')
    state = 'bare'
    for evidence in history:
        if evidence['at'] <= start:
            state = evidence['state']
        elif evidence['at'] < end and evidence['state'] != state:
            return None
    return qty(segment['mm']) * q(face['area']) * q(face['coefficients'][state])


def flag_rain_changes(tx, face_id):
    face = tx.get('face', face_id)
    for key, segment in tx.all('rain').items():
        if segment['face'] != face_id:
            continue
        revised = rain_amount(tx, face, segment)
        current = None if segment['credited'] is None else q(segment['credited'])
        if revised != current:
            discrepancy(tx, key, face['well'], segment['position'], current, revised)
    refresh(tx, 'well:' + face['well'])


def discrepancy(tx, key, well, place, current, revised):
    tx.put('rain_difference', key, {'well': well, 'position': place, 'credited': current, 'revised': revised,
                                    'state': 'pending', 'responsibility': 'liquid'})
    pending(tx, well, 'difference:' + key, True)


def legacy_quota(d):
    if 'legacy_limit' not in d:
        return None
    value = qty(d['legacy_limit'])
    if value.denominator != 1:
        raise ValueError('旧凭证处理上限须为非负整数')
    return value.numerator


def accrue(tx, d):
    from .ledger import catchup, mass_at
    face_id, shift = d['face'], identity(d['shift'])
    face = tx.get('face', face_id)
    well = face['well']
    start, end = utc(d['start']), utc(d['end'])
    if not start < end <= tx.at:
        raise ValueError('班次起止无效')
    key = f'{face_id}:{shift}'
    old = tx.get('shift', key, optional=True)
    coefficient = qty(d['production_per_kg'])
    details = {}
    if old:
        require((start, end, coefficient) == (old['start'], old['end'], q(old['production_per_kg'])), 'shift_already_closed')
    else:
        report = catchup(tx, face_id, tx.seq - 1, legacy_quota(d))
        if not report['complete']:
            return {'state': 'pending', 'reasons': ['legacy_compaction_backlog'], 'catchup': report}
        mass = mass_at(tx, face_id, start)
        volume = mass * coefficient
        tx.put('shift', key, {'face': face_id, 'start': start, 'end': end, 'mass': mass,
                              'production_per_kg': coefficient, 'liters': volume,
                              'basis_seq': tx.seq - 1}, new=True)
        if volume:
            inflow(tx, well, volume, 'shift:' + key, face.get('exception'))
        details = {'shift': key, 'mass': str(mass), 'liters': str(volume), 'catchup': report}
    outcomes = {}
    for raw in d.get('rain', []):
        item = {**raw, 'face': face_id}
        rain_id = identity(item['id'])
        require(start <= utc(item['start']) < utc(item['end']) <= end, 'rain_outside_shift')
        item.update(start=utc(item['start']), end=utc(item['end']))
        for existing_id, existing in tx.all('rain').items():
            require(existing_id == rain_id or existing['face'] != face_id or
                    existing['end'] <= item['start'] or item['end'] <= existing['start'], 'rain_overlap')
        amount = rain_amount(tx, face, item)
        place = 'well:' + well
        previous = tx.get('rain', rain_id, optional=True)
        if previous:
            require(previous['face'] == face_id and previous['shift'] == key and
                    previous['start'] == item['start'] and previous['end'] == item['end'], 'rain_scope_conflict')
            evidence = tx.evidence('rain:' + rain_id, {**d, 'receipt': item.get('evidence', d['request'] + ':' + rain_id), 'replaces': item.get('replaces'), 'reading': item})
            credited = None if previous['credited'] is None else q(previous['credited'])
            tx.put('rain', rain_id, {**previous, 'mm': item['mm'], 'evidence': evidence})
            if credited != amount:
                discrepancy(tx, rain_id, well, previous['position'], credited, amount)
            else:
                diff = tx.get('rain_difference', rain_id, optional=True)
                if diff and diff['state'] == 'pending':
                    tx.put('rain_difference', rain_id, {**diff, 'revised': amount, 'state': 'resolved', 'witness': evidence})
                    pending(tx, well, 'difference:' + rain_id, False)
        else:
            evidence = tx.evidence('rain:' + rain_id, {**d, 'receipt': 'rain-evidence:' + rain_id,
                                                       'replaces': None, 'reading': item})
            credited = amount if not old else None
            if credited:
                place = inflow(tx, well, credited, 'rain:' + rain_id, face.get('exception'))
            tx.put('rain', rain_id, {**item, 'shift': key, 'credited': credited, 'position': place, 'evidence': evidence}, new=True)
            if credited is None:
                discrepancy(tx, rain_id, well, place, None, amount)
        outcomes[rain_id] = None if amount is None else str(amount)
    refresh(tx, 'well:' + well)
    return {'rain_liters': outcomes, **details}


def pump_plan(tx, d):
    pump = tx.get('pump', d['pump'])
    require(pump['available'], 'pump_unavailable')
    well, pool = tx.get('position', 'well:' + d['well']), tx.get('position', 'pool:' + d['pool'])
    require(well['category'] == pool['category'], 'liquid_category_mismatch')
    require(pool['capacity'] is None or q(pool['capacity']) > q(pool['liters']), 'destination_full')
    tx.put('pump_plan', d['id'], {**d, 'generation': pump['generation'], 'remaining': qty(d['liters'], True),
                                   'state': 'active', 'last_receipt': None}, new=True)


def pump(tx, d):
    plan = tx.get('pump_plan', d['plan'])
    asset = tx.get('pump', plan['pump'])
    require(asset['available'] and d['generation'] == plan['generation'] == asset['generation'] and plan['state'] == 'active', 'pump_plan_obsolete')
    amount = qty(d['liters'], True)
    require(amount <= q(plan['remaining']), 'pump_commitment_exceeded')
    require(tx.at >= plan['at'], 'physical_time_regression')
    a, b = 'well:' + plan['well'], 'pool:' + plan['pool']
    move(tx, a, b, amount)
    rest = q(plan['remaining']) - amount
    tx.put('pump_plan', d['plan'], {**plan, 'remaining': rest, 'state': 'active' if rest else 'finished', 'last_receipt': d['receipt']})
    tx.put('pump', plan['pump'], {**asset, 'last_receipt': d['receipt'], 'last_at': tx.at})
    refresh(tx, a)


def pump_fault(tx, d):
    key = d['pump']
    asset = tx.get('pump', key)
    require(d['generation'] == asset['generation'], 'old_pump_generation')
    require(tx.at >= asset.get('last_at', ''), 'physical_time_regression')
    tx.put('pump', key, {**asset, 'generation': asset['generation'] + 1, 'available': False, 'fault_at': tx.at,
                          'before_fault_receipt': asset.get('last_receipt')})
    for ident, plan in tx.all('pump_plan').items():
        if plan['pump'] == key and plan['state'] == 'active':
            tx.put('pump_plan', ident, {**plan, 'cancelled_liters': plan['remaining'], 'remaining': 0, 'state': 'fault_closed'})


def pump_test(tx, d):
    asset = tx.get('pump', d['pump'])
    require(d['generation'] == asset['generation'], 'old_pump_generation')
    require(d['passed'] is True and tx.at >= asset.get('fault_at', ''), 'pump_test_failed')
    tx.put('pump', d['pump'], {**asset, 'available': True, 'test': d['receipt']})


def reconcile(tx, d):
    from .haul import reconcile_trip
    if 'trip' in d:
        return reconcile_trip(tx, d)
    key = d['rain']
    diff = tx.get('rain_difference', key)
    require(diff['state'] == 'pending' and diff['revised'] is not None, 'rain_difference_unresolved')
    identity(d['witness'])
    rain = tx.get('rain', key)
    place = rain['position']
    require(d['position'] == place and d.get('source_evidence') == rain['evidence'], 'rain_source_unproven')
    delta = q(diff['revised']) - q(diff['credited'] or 0)
    if delta < 0:
        category = tx.get('position', place)['category']
        target = 'correction:' + category
        if not tx.get('position', target, optional=True):
            position(tx, target, category)
        move(tx, place, target, -delta, 'rain:' + key)
        staged = tx.get('pending_liquid', 'rain:' + key, optional=True)
        if staged and staged['source'] == place and q(staged['remaining']):
            rest = q(staged['remaining']) + delta
            tx.put('pending_liquid', 'rain:' + key, {**staged, 'remaining': rest})
            if not rest:
                pending(tx, diff['well'], 'rain:' + key, False)
    elif delta > 0:
        face = tx.get('face', rain['face'])
        place = inflow(tx, diff['well'], delta, 'rain:' + key, face.get('exception'))
    tx.put('rain', key, {**rain, 'credited': diff['revised'], 'position': place})
    tx.put('rain_difference', key, {**diff, 'state': 'resolved', 'witness': d['witness']})
    pending(tx, diff['well'], 'difference:' + key, False)
    refresh(tx, 'well:' + diff['well'])


from . import haul

ACTIONS = {f.__name__.replace('_', '-'): f for f in (configure, inspect, drain_fault, drain_test, collect, accrue,
           pump_plan, pump, pump_fault, pump_test, reconcile, haul.dispatch, haul.load, haul.depart, haul.sign,
           haul.return_liquid, haul.treat, haul.qualify)}
ACTIONS['return'] = ACTIONS.pop('return-liquid')
RECEIPTS = {'drain-test', 'collect', 'pump', 'pump-test', 'load', 'depart', 'sign', 'return', 'reconcile', 'treat'}
