"""罐车承诺、签收计量、差量复核及处理凭证。"""
from .store import identity, q, qty, require, utc


def qualify(tx, d):
    key = d['facility']
    facility = tx.get('facility', key)
    if type(d['qualified']) is not bool:
        raise ValueError('资格须为布尔值')
    evidence = tx.evidence('qualification:' + key, d)
    tx.put('facility', key, {**facility, 'qualified': d['qualified'], 'evidence': evidence})


def dispatch(tx, d):
    pool = tx.get('position', 'pool:' + d['pool'])
    truck = tx.get('truck', d['truck'])
    tank = tx.get('position', 'truck:' + d['truck'])
    facility = tx.get('facility', d['facility'])
    start, end = utc(d['start']), utc(d['end'])
    require(start <= tx.at <= end and start < end, 'trip_window')
    liters = qty(d['liters'], True)
    require(truck['trip'] is None and q(tank['liters']) == 0, 'truck_busy')
    require(facility['qualified'], 'facility_unqualified')
    require(pool['category'] == tank['category'] == facility['category'], 'liquid_category_mismatch')
    locked = sum(q(row['remaining']) for row in tx.all('trip').values() if row['state'] == 'loading' and row['pool'] == d['pool'])
    require(liters <= min(q(pool['liters']) - locked, q(tank['capacity'])), 'dispatch_capacity')
    from . import corrections
    corrections.ensure_dispatch_capacity(tx, d['pool'], liters, tx.at)
    tx.put('trip', d['id'], {**d, 'start': start, 'end': end, 'remaining': liters, 'loaded': 0,
                            'delivered': 0, 'returned': 0, 'loss': 0, 'state': 'loading'}, new=True)
    tx.put('truck', d['truck'], {**truck, 'trip': d['id']})


def load(tx, d):
    from .liquid import move
    from . import corrections
    key = d['trip']
    trip = tx.get('trip', key)
    amount = qty(d['liters'], True)
    require(trip['state'] == 'loading' and trip['at'] <= tx.at <= trip['end'], 'trip_not_loading')
    require(amount <= q(trip['remaining']), 'load_commitment_exceeded')
    slices = corrections.load_slices(tx, trip, amount)
    if slices is None:
        move(tx, 'pool:' + trip['pool'], 'truck:' + trip['truck'], amount)
    else:
        # 按全局可行安排选择池内来源，绝不按原 FIFO 顺序吃掉已留给更正的雨段 lot。
        for origin, part in slices:
            move(tx, 'pool:' + trip['pool'], 'truck:' + trip['truck'], part, origin)
    tx.put('trip', key, {**trip, 'remaining': q(trip['remaining']) - amount, 'loaded': q(trip['loaded']) + amount})


def depart(tx, d):
    trip = tx.get('trip', d['trip'])
    require(trip['state'] == 'loading' and trip['at'] <= tx.at <= trip['end'], 'trip_not_loading')
    source = 'truck:' + trip['truck']
    tx.physical(('position', source))
    if q(trip['loaded']) == 0:
        tx.put('truck', trip['truck'], {'trip': None})
        state = 'closed'
    else:
        state = 'departed'
    tx.put('trip', d['trip'], {**trip, 'remaining': 0, 'state': state, 'departed_at': tx.at})


def on_route(tx, key):
    trip = tx.get('trip', key)
    require(trip['state'] in ('departed', 'pending'), 'trip_not_in_transit')
    source = 'truck:' + trip['truck']
    tx.physical(('position', source))
    return trip, source, q(tx.get('position', source)['liters'])


def settle(tx, key, trip, source):
    balance = q(tx.get('position', source)['liters'])
    diff = tx.get('trip_difference', key, optional=True)
    outstanding = q(diff['remaining']) if diff else 0
    if not balance and not outstanding:
        tx.put('truck', trip['truck'], {'trip': None})
        state = 'closed'
    else:
        state = 'pending' if outstanding else 'departed'
    tx.put('trip', key, {**trip, 'state': state})
    return {'object': key, 'state': state, 'truck_liters': str(balance)}


def sign(tx, d):
    from .liquid import move
    key = d['trip']
    trip, source, balance = on_route(tx, key)
    require(d['facility'] == trip['facility'], 'wrong_facility')
    require(not trip.get('signature'), 'trip_already_signed')
    facility = tx.get('facility', trip['facility'])
    driver = None if d.get('driver_liters') is None else qty(d['driver_liters'])
    measured = None if d.get('facility_liters') is None else qty(d['facility_liters'])
    require(driver is not None or measured is not None, 'signature_no_measurement')
    require(max(driver or 0, measured or 0) <= balance, 'signature_exceeds_truck')
    if measured is not None:
        identity(d['facility_witness'])
    agreed = min(driver or 0, measured or 0) if facility['qualified'] and tx.at <= trip['end'] else 0
    if agreed:
        move(tx, source, 'facility:' + trip['facility'], agreed)
    discrepancy = max(driver or 0, measured or 0) - agreed
    if discrepancy:
        tx.put('trip_difference', key, {'remaining': discrepancy, 'original': discrepancy,
                                       'signature': d['receipt'], 'responsibility': 'driver_facility', 'position': source}, new=True)
    tx.put('signature', d['receipt'], {**d, 'agreed': agreed, 'qualified': facility['qualified']}, new=True)
    return settle(tx, key, {**trip, 'delivered': q(trip['delivered']) + agreed, 'signature': d['receipt']}, source)


def return_liquid(tx, d):
    from .liquid import move
    key = d['trip']
    trip, source, balance = on_route(tx, key)
    amount = qty(d['liters'], True)
    diff = tx.get('trip_difference', key, optional=True)
    require(amount <= balance - (q(diff['remaining']) if diff else 0), 'return_not_proven')
    move(tx, source, 'pool:' + d['pool'], amount, d.get('origin'))
    return settle(tx, key, {**trip, 'returned': q(trip['returned']) + amount}, source)


def reconcile_trip(tx, d):
    from .liquid import move, position
    key = d['trip']
    trip, source, _ = on_route(tx, key)
    diff = tx.get('trip_difference', key)
    amount = qty(d['liters'], True)
    identity(d['witness'])
    require(d.get('signature') == diff['signature'] and amount <= q(diff['remaining']), 'difference_not_proven')
    destination = d['position']
    if destination == 'facility:' + trip['facility']:
        require(tx.get('facility', trip['facility'])['qualified'], 'facility_unqualified')
        field = 'delivered'
    elif destination.startswith('pool:'):
        field = 'returned'
    elif destination == 'loss':
        category = tx.get('position', source)['category']
        destination = 'loss:' + category
        if not tx.get('position', destination, optional=True):
            position(tx, destination, category)
        field = 'loss'
    else:
        require(False, 'wrong_difference_destination')
    move(tx, source, destination, amount, d.get('origin'))
    tx.put('trip_difference', key, {**diff, 'remaining': q(diff['remaining']) - amount,
                                    'last_reconciliation': d['receipt']})
    return settle(tx, key, {**trip, field: q(trip[field]) + amount}, source)


def treat(tx, d):
    from .liquid import move
    key = d['facility']
    tx.get('facility', key)
    move(tx, 'facility:' + key, 'treated:' + key, qty(d['liters'], True), d.get('origin'))
