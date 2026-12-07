"""火炬时段和有来源的终端计量。"""
from .store import identity, q, qty, require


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
        require(amount <= q(share['remaining']), 'gas_source_exhausted')
        booking = None
        if stage == 'unburned' and d.get('booking'):
            # 引用预约的未燃回执：沿用实物份额与回执身份检查，再核对预约归属、
            # 开放状态与累计兑现量。冲突预约不可直接兑现，须先撤销或重新办理。
            booking_id = identity(d['booking'])
            booking = tx.get('gas_booking', booking_id)
            require(booking.get('share') == d['share'] and booking.get('flare') == flare,
                    'booking_receipt_mismatch', booking=booking_id)
            require(booking.get('status') == 'active', 'booking_not_open',
                    booking=booking_id, status=booking.get('status'))
            fulfilled_before = q(booking.get('fulfilled_sl', 0))
            require(amount + fulfilled_before <= q(booking['sl']), 'booking_over_fulfillment',
                    booking=booking_id, booked_sl=booking['sl'],
                    fulfilled_sl=str(fulfilled_before), amount_sl=str(amount))
        field = 'burned' if stage == 'burn' else 'unburned'
        require(field != 'burned' or q(session['burned']) + amount <= q(asset['capacity']), 'flare_capacity')
        session[field] = q(session[field]) + amount
        new_share_remaining = q(share['remaining']) - amount
        tx.put('gas_share', d['share'], {**share, field: q(share[field]) + amount,
                                        'remaining': new_share_remaining})
        if booking is not None:
            fulfilled_after = fulfilled_before + amount
            booking_update = {**booking, 'fulfilled_sl': str(fulfilled_after),
                              'last_receipt': d['receipt'], 'last_fulfilled_at': tx.at}
            if fulfilled_after >= q(booking['sl']):
                booking_update['status'] = 'fulfilled'
            elif new_share_remaining == 0 and fulfilled_after < q(booking['sl']):
                # 预约量中此前已被原火炬入口确认燃烧、无法再按未燃交接的部分，
                # 随最后一笔未燃回执结清为 short_closed；时刻保持公布值不变。
                booking_update['status'] = 'closed_short'
                booking_update['short_sl'] = str(q(booking['sl']) - fulfilled_after)
            tx.put('gas_booking', booking['id'], booking_update)
    else:
        raise ValueError('未知火炬回执种类')
    tx.put('flare_receipt', d['receipt'], {**d, 'state': session['state']}, new=True)
    tx.put('flare_window', key, session)
    if stage == 'unburned':
        # 新的实际未燃量可能让在先公布的预约落入超载窗口：标记冲突与所涉窗口，
        # 但不改时刻、不把预约记成排放；冲突预约继续占额度。
        from .gas import reconcile_quota
        reconcile_quota(tx, flare)
    return {'object': key, 'state': session['state']}
