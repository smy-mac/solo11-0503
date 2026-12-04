"""火炬时段和有来源的终端计量。"""
from .store import identity, q, qty, require
from .meter import check_named_receipt


def flare_receipt(tx, d):
    from .gas import cancel
    flare, window = d['flare'], identity(d['window'])
    asset = tx.get('flare', flare)
    key = flare + ':' + window
    session = tx.get('flare_window', key, optional=True) or {'state': 'waiting', 'intervals': [], 'burned': 0, 'unburned': 0}
    stage = d['kind']
    if stage in ('ignite', 'stable', 'extinguish'):
        allowed = {'ignite': ('waiting', 'extinguished'), 'stable': ('ignited',), 'extinguish': ('ignited', 'stable')}
        require(session['state'] in allowed[stage] and tx.at >= session.get('transition_at', ''), 'flare_transition')
        state = {'ignite': 'ignited', 'stable': 'stable', 'extinguish': 'extinguished'}[stage]
        if stage == 'stable':
            session['intervals'].append({'id': d['receipt'], 'start': tx.at, 'end': None})
        if stage == 'extinguish':
            if session['state'] == 'stable':
                session['intervals'][-1]['end'] = tx.at
            cancel(tx, flare=flare, window=window)
        session.update(state=state, transition_at=tx.at)
    elif stage in ('burn', 'unburned'):
        amount = qty(d['sl'], True)
        share = tx.get('gas_share', d['share'])
        require(share['flare'] == flare and share['window'] == window, 'wrong_gas_source')
        require(tx.at >= share['at'], 'physical_time_regression')
        if stage == 'burn':
            valid = any(row['id'] == d.get('interval') and row['start'] <= tx.at and (row['end'] is None or tx.at < row['end'])
                        for row in session['intervals'])
            if not valid:
                tx.put('flare_difference', d['receipt'], {**d, 'reason': 'outside_stable_interval', 'responsibility': 'flare'}, new=True)
                tx.put('flare_receipt', d['receipt'], {**d, 'state': 'pending'}, new=True)
                return {'state': 'pending', 'reasons': ['outside_stable_interval']}
        tx.physical(('gas_share', d['share']))
        share = tx.get('gas_share', d['share'])
        # 窗口尚有未冻结总表读数时，按“所有已确认读数仍可兑现”全局裁决；
        # 没有总表账的旧窗口走原来的单份额余额校验。
        check_named_receipt(tx, flare, window, d['share'], amount)
        field = 'burned' if stage == 'burn' else 'unburned'
        require(field != 'burned' or q(session['burned']) + amount <= q(asset['capacity']), 'flare_capacity')
        session[field] = q(session[field]) + amount
        tx.put('gas_share', d['share'], {**share, field: q(share[field]) + amount, 'remaining': q(share['remaining']) - amount})
    else:
        raise ValueError('未知火炬回执种类')
    tx.put('flare_receipt', d['receipt'], {**d, 'state': session['state']}, new=True)
    tx.put('flare_window', key, session)
    return {'object': key, 'state': session['state']}
