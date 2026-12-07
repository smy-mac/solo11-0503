"""井况、分支额度、实抽及修井复役。"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from .store import Rejected, identity, number, q, qty, require
from . import liquid
from .coupling import liquid_blocks

# 火炬未燃甲烷滚动额度：任意半开连续窗口 [t, t+60min)。
# 恰隔 60 分钟的两笔分别落在相邻半开窗口，不共占一个窗口。
QUOTA_WINDOW_MINUTES = 60
BOOKING_OPEN_STATES = ('active', 'conflict')
BOOKING_TERMINAL_STATES = ('cancelled', 'fulfilled', 'closed_short')
BOOKING_POLICIES = ('busy_aware', 'earliest')
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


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


# ---------------------------------------------------------------------------
# 火炬未燃甲烷 60 分钟滚动额度、成组预约与兑现衔接
#
# 占额度的实物量只有两类：
#   1. 已登记的“未燃”火炬回执（按该份气实抽时登记的甲烷比例换算）；
#   2. 已签发且尚未兑现的预约（含已标冲突、待值班员撤销/重办的预约——
#      冲突不释放它原占的额度）。
# 已燃回执只扣实物份额，不占甲烷额度；燃烧还会缩小在约气份的可兑现余额。
# 所有甲烷量一律用 fractions.Fraction 精确核算。
# ---------------------------------------------------------------------------

def parse_business_time(value):
    """解析带时区的业务时刻并归一到 UTC；裸时间拒绝。"""
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('时间须带时区')
    return stamp.astimezone(timezone.utc)


def iso_time(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds')


def timedelta_micros(delta):
    return delta.days * 86400 * 10**6 + delta.seconds * 10**6 + delta.microseconds


def overlap_micros(start_a, end_a, start_b, end_b):
    """两个半开区间的重叠微秒数；端点相接（含一端、不含另一端）不算重叠。"""
    left = max(start_a, start_b)
    right = min(end_a, end_b)
    if right <= left:
        return 0
    return timedelta_micros(right - left)


def window_violations(entries, limit, window):
    """检查全部长度为 window 的半开窗口。

    entries 为 (时刻 datetime, 甲烷 Fraction, 来源引用) 列表。
    任意超载窗口都可把其左端点移到窗内最早一笔的时刻而不丢失成员，
    因此只需以每一笔的时刻为左锚点枚举 [t, t+window)。
    恰隔一个 window 的两笔满足 t2 == t1+window，右开区间使它们不共窗。
    """
    if limit is None:
        return []
    ordered = sorted(entries, key=lambda item: (item[0], item[2]))
    found = {}
    for anchor, _, _ in ordered:
        end = anchor + window
        members = [item for item in ordered if anchor <= item[0] < end]
        load = sum((item[1] for item in members), Fraction(0))
        if load <= limit:
            continue
        start_text, end_text = iso_time(anchor), iso_time(end)
        key = (start_text, end_text)
        if key in found:
            continue
        found[key] = {
            'start': start_text,
            'end': end_text,
            'window_minutes': int(window.total_seconds() // 60),
            'load_methane': str(load),
            'limit_methane': str(limit),
            'members': [item[2] for item in members],
            'detail': [{'ref': ref, 'at': iso_time(at), 'methane_sl': str(methane)}
                       for at, methane, ref in members],
        }
    return list(found.values())


def collect_occupancy(shares, receipts, bookings, flare):
    """汇总指定火炬当前占用滚动额度的全部条目。

    shares/receipts/bookings 均为 kind -> 实体数据 的映射（事务内 tx.all 或
    双截止快照均可）。预约的有效待交量取“预约未交升数”与“气份当前余额”
    的较小值：燃烧已扣掉的气不可能再按未燃兑现，其额度占用随之收缩。
    """
    entries = []
    for receipt_id, receipt in receipts.items():
        if receipt.get('kind') != 'unburned' or receipt.get('state') == 'pending':
            continue
        if receipt.get('flare') != flare:
            continue
        share = shares.get(receipt.get('share'))
        if share is None:
            continue
        amount = q(receipt['sl'])
        if amount <= 0:
            continue
        methane = amount * q(share.get('methane', '1'))
        entries.append((parse_business_time(receipt['at']), methane, 'receipt:' + receipt_id))
    for booking_id, booking in bookings.items():
        if booking.get('flare') != flare or booking.get('status') not in BOOKING_OPEN_STATES:
            continue
        share = shares.get(booking.get('share'))
        if share is None:
            continue
        booked = q(booking['sl'])
        fulfilled = q(booking.get('fulfilled_sl', 0))
        pending_booking = max(Fraction(0), booked - fulfilled)
        effective_gas = min(pending_booking, q(share.get('remaining', 0)))
        if effective_gas <= 0:
            continue
        methane = effective_gas * q(share.get('methane', booking.get('methane_fraction', '1')))
        entries.append((parse_business_time(booking['chosen']), methane, 'booking:' + booking_id))
    return entries


def quota_config(tx, d):
    """可选的火炬甲烷滚动额度配置（每火炬一份，可重复提交修订）。

    字段：flare、limit_methane（任意 60 分钟窗口未燃甲烷标准升上限）、
    window_minutes（默认 60）、policy（busy_aware 默认 / earliest）、
    busy（可选的已知繁忙时段 [{id,start,end}]，仅作选择依据，不是硬约束）。
    未配置的火炬/旧账不启用额度核算，原有实抽与火炬回执链路不变。
    """
    flare = identity(d['flare'])
    limit = qty(d['limit_methane'], True)
    window_minutes = d.get('window_minutes', QUOTA_WINDOW_MINUTES)
    require(isinstance(window_minutes, int) and not isinstance(window_minutes, bool)
            and window_minutes > 0, 'invalid_quota_window')
    policy = d.get('policy', 'busy_aware')
    require(policy in BOOKING_POLICIES, 'invalid_booking_policy', policy=policy)
    busy = []
    seen = set()
    for item in d.get('busy', []):
        busy_id = identity(item['id'])
        require(busy_id not in seen, 'duplicate_busy_window', id=busy_id)
        seen.add(busy_id)
        start, end = parse_business_time(item['start']), parse_business_time(item['end'])
        require(end > start, 'invalid_busy_window', id=busy_id)
        busy.append({'id': busy_id, 'start': iso_time(start), 'end': iso_time(end)})
    doc = {'flare': flare, 'limit_methane': str(limit), 'window_minutes': window_minutes,
           'policy': policy, 'busy': busy, 'configured_at': tx.at}
    tx.put('quota_config', flare, doc)
    return {'object': 'quota_config:' + flare, 'state': 'configured', 'flare': flare,
            'limit_methane': str(limit), 'window_minutes': window_minutes,
            'policy': policy, 'busy_windows': busy}


def _merged_busy(cfg, extra):
    busy = [dict(item) for item in (cfg or {}).get('busy', [])]
    seen = {item['id'] for item in busy}
    for item in extra or []:
        busy_id = identity(item['id'])
        require(busy_id not in seen, 'duplicate_busy_window', id=busy_id)
        seen.add(busy_id)
        start, end = parse_business_time(item['start']), parse_business_time(item['end'])
        require(end > start, 'invalid_busy_window', id=busy_id)
        busy.append({'id': busy_id, 'start': iso_time(start), 'end': iso_time(end)})
    return [(parse_business_time(item['start']), parse_business_time(item['end']), item['id'])
            for item in busy]


def _basis_text(policy, member, candidate_index, chosen, overlap_minutes, feasible_count):
    if policy == 'earliest':
        return (f"策略 earliest：本组共找到 {feasible_count} 套联合可行时刻组合，"
                f"按所选时刻字典序最早（尽快办结）稳定排序；本笔 {member['id']} 取第 "
                f"{candidate_index + 1} 个候选时刻 {chosen}（共 {len(member['candidates'])} 个候选）。")
    overlap_text = str(overlap_minutes)
    return (f"默认策略 busy_aware：成组联合求解并整组裁定，共 {feasible_count} 套可行组合；"
            f"在全部满足 60 分钟半开窗口甲烷上限与实物余额的组合中，优先选择各笔前向 60 分钟"
            f"占用足迹与已知繁忙时段重叠总量最小的方案，重叠相同时按所选时刻从早到晚稳定排序。"
            f"本笔 {member['id']} 取第 {candidate_index + 1} 个候选时刻 {chosen}，"
            f"其窗口足迹与繁忙时段重叠 {overlap_text} 分钟。繁忙时段仅作选择依据，"
            f"唯一候选落在繁忙时段内且额度充足时仍照常签发。")


def booking_group(tx, d):
    """成组预约：一组请求要么找到一套同时兑现的时刻并整体入账，要么整组退回。

    每个成员指定一份已实抽气份 share、要交接的标准升数 sl 和有限个候选时刻；
    候选时刻不得早于本次签发业务时刻或该气份实抽时刻。每份气同时只挂一条
    未兑现预约，预约量不得超过气份当前余额。组内联合做全部滚动半开窗口核算，
    已公布的在先预约时刻固定不动，组内搜索不得挤压或挪动它们。
    """
    group_id = identity(d['id'])
    flare = identity(d['flare'])
    cfg = tx.get('quota_config', flare, optional=True)
    limit = q(cfg['limit_methane']) if cfg else None
    window_minutes = int(cfg['window_minutes']) if cfg else QUOTA_WINDOW_MINUTES
    window = timedelta(minutes=window_minutes)
    policy = d.get('policy', (cfg or {}).get('policy', 'earliest'))
    require(policy in BOOKING_POLICIES, 'invalid_booking_policy', policy=policy)
    busy_windows = _merged_busy(cfg, d.get('busy'))

    raw_members = d.get('requests')
    require(isinstance(raw_members, list) and raw_members, 'booking_group_empty')

    all_bookings = tx.all('gas_booking')
    all_shares = tx.all('gas_share')
    members = []
    group_shares = set()
    for raw in raw_members:
        bid = identity(raw['id'])
        require(bid not in all_bookings, 'booking_exists', id=bid)
        share_id = identity(raw['share'])
        share = all_shares.get(share_id)
        require(share is not None, 'unknown_entity', object='gas_share:' + share_id)
        require(share.get('flare') == flare, 'booking_flare_mismatch',
                id=bid, share=share_id, share_flare=share.get('flare'), flare=flare)
        amount = qty(raw['sl'], True)
        ratio = q(share.get('methane', '1'))
        methane = amount * ratio

        candidates = raw.get('candidates')
        require(isinstance(candidates, list) and candidates, 'booking_candidates_required', id=bid)
        candidate_times, seen = [], set()
        for candidate in candidates:
            moment = parse_business_time(candidate)
            text = iso_time(moment)
            require(text not in seen, 'duplicate_candidate', id=bid, at=text)
            seen.add(text)
            require(moment >= parse_business_time(tx.at), 'candidate_before_issue',
                    id=bid, at=text, issued_at=tx.at)
            require(moment >= parse_business_time(share['at']), 'candidate_before_extraction',
                    id=bid, at=text, extracted_at=share['at'])
            candidate_times.append(moment)

        require(share_id not in group_shares, 'share_booking_exists', share=share_id)
        group_shares.add(share_id)
        for existing in all_bookings.values():
            if existing.get('share') == share_id and existing.get('status') in BOOKING_OPEN_STATES:
                raise Rejected('share_booking_exists', share=share_id, booking=existing.get('id'))
        balance = q(share.get('remaining', 0))
        require(amount <= balance, 'booking_balance_exceeded', id=bid, share=share_id,
                requested_sl=str(amount), balance_sl=str(balance))

        members.append({'id': bid, 'share': share_id, 'sl': amount, 'ratio': ratio,
                        'methane': methane, 'candidates': candidate_times})

    base_entries = collect_occupancy(all_shares, tx.all('flare_receipt'), all_bookings, flare)
    new_refs = {'booking:' + member['id'] for member in members}
    n = len(members)
    order = sorted(range(n), key=lambda i: (len(members[i]['candidates']), i))

    def blocking_violations(extra):
        violations = window_violations(base_entries + extra, limit, window)
        # 与本组新预约无关的既有超载（例如待处理的冲突预约）不阻断本组中
        # 远离冲突窗口的选择；但凡涉及本组成员的超载一律不可受理。
        return [item for item in violations if any(ref in new_refs for ref in item['members'])]

    solutions = []
    choice = {}

    def search(position):
        if position == len(order):
            extra = [(members[i]['candidates'][choice[i]], members[i]['methane'],
                      'booking:' + members[i]['id']) for i in range(n)]
            if not blocking_violations(extra):
                solutions.append(dict(choice))
            return
        index = order[position]
        for candidate_index, _moment in enumerate(members[index]['candidates']):
            choice[index] = candidate_index
            extra = [(members[i]['candidates'][choice[i]], members[i]['methane'],
                      'booking:' + members[i]['id']) for i in choice]
            if not blocking_violations(extra):
                search(position + 1)
        choice.pop(index, None)

    search(0)
    require(solutions, 'booking_group_infeasible', flare=flare,
            limit_methane=str(limit) if limit is not None else None,
            window_minutes=window_minutes, policy=policy,
            requests=[{'id': m['id'], 'share': m['share'], 'sl': str(m['sl']),
                       'methane_sl': str(m['methane']),
                       'candidates': [iso_time(t) for t in m['candidates']]} for m in members])

    def rank_key(selection):
        chosen_times = [members[i]['candidates'][selection[i]] for i in range(n)]
        time_key = tuple(sorted(timedelta_micros(t - EPOCH) for t in chosen_times))
        index_key = tuple(selection[i] for i in range(n))
        if policy == 'earliest':
            return (0, time_key, index_key)
        busy_cost = 0
        for i, moment in enumerate(chosen_times):
            footprint_end = moment + window
            busy_cost += sum(overlap_micros(moment, footprint_end, start, end)
                             for start, end, _bid in busy_windows)
        return (busy_cost, time_key, index_key)

    best = min(solutions, key=rank_key)

    def option_view(selection):
        assignment = {members[i]['id']: iso_time(members[i]['candidates'][selection[i]])
                      for i in range(n)}
        indices = {members[i]['id']: selection[i] for i in range(n)}
        cost = sum(overlap_micros(members[i]['candidates'][selection[i]],
                                  members[i]['candidates'][selection[i]] + window,
                                  start, end)
                   for i in range(n) for start, end, _bid in busy_windows)
        return {'assignment': assignment, 'candidate_index': indices,
                'busy_overlap_minutes': str(Fraction(cost, 60 * 10**6))}

    ranked_options = sorted(((rank_key(sel), option_view(sel), sel) for sel in solutions),
                            key=lambda item: item[0])
    selection_options = []
    for rank, (_key, view, sel) in enumerate(ranked_options):
        view = {**view, 'rank': rank + 1, 'selected': sel == best}
        selection_options.append(view)

    booked_views, member_docs = [], []
    for i, member in enumerate(members):
        ci = best[i]
        chosen = member['candidates'][ci]
        overlap_micros_total = sum(overlap_micros(chosen, chosen + window, start, end)
                                   for start, end, _bid in busy_windows)
        overlap_minutes = Fraction(overlap_micros_total, 60 * 10**6)
        basis = _basis_text(policy, member, ci, iso_time(chosen), overlap_minutes, len(solutions))
        doc = {'id': member['id'], 'group': group_id, 'flare': flare, 'share': member['share'],
               'sl': str(member['sl']), 'methane_fraction': str(member['ratio']),
               'methane_sl': str(member['methane']),
               'candidates': [iso_time(t) for t in member['candidates']],
               'candidate_index': ci, 'chosen': iso_time(chosen),
               'status': 'active', 'fulfilled_sl': '0',
               'policy': policy, 'selection_basis': basis,
               'busy_overlap_minutes': str(overlap_minutes),
               'feasible_assignments': len(solutions),
               'issued_at': tx.at, 'conflict_windows': []}
        tx.put('gas_booking', member['id'], doc, new=True)
        member_docs.append(doc)
        booked_views.append({'id': member['id'], 'share': member['share'],
                             'sl': str(member['sl']), 'methane_fraction': str(member['ratio']),
                             'methane_sl': str(member['methane']), 'candidate_index': ci,
                             'chosen': doc['chosen'], 'status': 'active', 'policy': policy,
                             'busy_overlap_minutes': str(overlap_minutes), 'basis': basis})

    tx.put('gas_booking_group', group_id,
           {'id': group_id, 'flare': flare, 'policy': policy, 'at': tx.at,
            'busy': [{'id': bid, 'start': iso_time(start), 'end': iso_time(end)}
                     for start, end, bid in busy_windows],
            'limit_methane': str(limit) if limit is not None else None,
            'window_minutes': window_minutes, 'feasible_assignments': len(solutions),
            'selection_options': selection_options,
            'members': [{'id': doc['id'], 'share': doc['share'], 'sl': doc['sl'],
                         'methane_sl': doc['methane_sl'], 'candidate_index': doc['candidate_index'],
                         'chosen': doc['chosen']} for doc in member_docs]}, new=True)

    reconcile_quota(tx, flare)
    report = quota_report_tx(tx, flare)
    return {'object': group_id, 'group': group_id, 'flare': flare, 'policy': policy,
            'feasible_assignments': len(solutions), 'selection_options': selection_options,
            'bookings': booked_views,
            'selection_basis': [view['basis'] for view in booked_views],
            'quota': report}


def booking_cancel(tx, d):
    """撤销一条未兑现预约（含冲突预约）。撤销后其额度释放，气份可重新预约。"""
    booking_id = identity(d['id'])
    booking = tx.get('gas_booking', booking_id)
    require(booking.get('status') in BOOKING_OPEN_STATES, 'booking_not_open',
            id=booking_id, status=booking.get('status'))
    tx.put('gas_booking', booking_id, {**booking, 'status': 'cancelled',
                                       'cancelled_at': tx.at,
                                       'cancel_reason': d.get('reason', '')})
    reconcile_quota(tx, booking['flare'])
    return {'object': booking_id, 'id': booking_id, 'state': 'cancelled',
            'flare': booking['flare']}


def reconcile_quota(tx, flare):
    """按当前实物未燃回执与在约预约重算滚动窗口，把受影响预约标为冲突。

    冲突只加标记和所涉窗口，绝不改时刻、绝不把预约当作已排放；冲突预约继续
    占用原额度，直到值班员撤销或重新办理。返回本次状态发生变化的预约 id。
    """
    cfg = tx.get('quota_config', flare, optional=True)
    if cfg is None:
        return []
    limit = q(cfg['limit_methane'])
    window = timedelta(minutes=int(cfg['window_minutes']))
    entries = collect_occupancy(tx.all('gas_share'), tx.all('flare_receipt'),
                                tx.all('gas_booking'), flare)
    violations = window_violations(entries, limit, window)
    involved = defaultdict(list)
    for violation in violations:
        for ref in violation['members']:
            if ref.startswith('booking:'):
                involved[ref.split(':', 1)[1]].append(violation)
    changed = []
    for booking_id, booking in tx.all('gas_booking').items():
        if booking.get('flare') != flare or booking.get('status') not in BOOKING_OPEN_STATES:
            continue
        windows = involved.get(booking_id, [])
        if windows:
            if booking.get('status') != 'conflict' or booking.get('conflict_windows') != windows:
                tx.put('gas_booking', booking_id, {**booking, 'status': 'conflict',
                                                    'conflict_windows': windows,
                                                    'conflict_at': tx.at,
                                                    'conflict_code': 'quota_window_exceeded'})
                changed.append(booking_id)
        elif booking.get('status') == 'conflict':
            tx.put('gas_booking', booking_id, {**booking, 'status': 'active',
                                                'conflict_windows': [],
                                                'conflict_cleared_at': tx.at})
            changed.append(booking_id)
    return changed


def _quota_view(shares, receipts, bookings, configs, flare):
    cfg = configs.get(flare)
    if cfg is None:
        return None
    limit = q(cfg['limit_methane'])
    window = timedelta(minutes=int(cfg['window_minutes']))
    entries = collect_occupancy(shares, receipts, bookings, flare)
    violations = window_violations(entries, limit, window)
    booking_views = []
    for booking_id, booking in sorted(bookings.items()):
        if booking.get('flare') != flare:
            continue
        share = shares.get(booking.get('share'), {})
        booked = q(booking['sl'])
        fulfilled = q(booking.get('fulfilled_sl', 0))
        booking_remaining = max(Fraction(0), booked - fulfilled)
        effective = (min(booking_remaining, q(share.get('remaining', 0)))
                    if booking.get('status') in BOOKING_OPEN_STATES else Fraction(0))
        ratio = q(share.get('methane', booking.get('methane_fraction', '1')))
        booking_views.append({'id': booking_id, 'group': booking.get('group'),
                              'share': booking.get('share'), 'status': booking.get('status'),
                              'chosen': booking.get('chosen'), 'policy': booking.get('policy'),
                              'sl_booked': str(booked), 'sl_fulfilled': str(fulfilled),
                              'booking_remaining_sl': str(booking_remaining),
                              'effective_pending_gas_sl': str(effective),
                              'pending_methane_sl': str(effective * ratio),
                              'methane_sl': booking.get('methane_sl'),
                              'candidate_index': booking.get('candidate_index'),
                              'busy_overlap_minutes': booking.get('busy_overlap_minutes'),
                              'conflict_windows': booking.get('conflict_windows', []),
                              'selection_basis': booking.get('selection_basis')})
    actual = []
    for receipt_id, receipt in sorted(receipts.items()):
        if receipt.get('kind') != 'unburned' or receipt.get('state') == 'pending':
            continue
        if receipt.get('flare') != flare:
            continue
        share = shares.get(receipt.get('share'), {})
        actual.append({'receipt': receipt_id, 'at': receipt.get('at'),
                       'share': receipt.get('share'), 'sl': str(q(receipt['sl'])),
                       'methane_sl': str(q(receipt['sl']) * q(share.get('methane', '1'))),
                       'booking': receipt.get('booking')})
    return {'flare': flare, 'limit_methane': str(limit),
            'window_minutes': int(cfg['window_minutes']), 'busy_windows': cfg.get('busy', []),
            'occupancy': [{'at': iso_time(moment), 'methane_sl': str(methane), 'ref': ref}
                          for moment, methane, ref in sorted(entries, key=lambda e: e[0])],
            'violations': violations, 'bookings': booking_views, 'actual_unburned': actual}


def quota_report_tx(tx, flare=None):
    """事务内查询额度截面（供受理返回与链路内部使用）。"""
    configs = tx.all('quota_config')
    flares = [flare] if flare else sorted(configs)
    return {name: _quota_view(tx.all('gas_share'), tx.all('flare_receipt'),
                              tx.all('gas_booking'), configs, name)
            for name in flares if name in configs}


def quota_report(db, at=None, seq=None):
    """双截止额度/预约核对入口：基于审计事实快照重算，可按业务时刻或提交序号回看。"""
    from .audit import snapshot
    state = snapshot(db, at, seq)
    configs = state.get('quota_config', {})
    return {flare: view for flare in configs
            if (view := _quota_view(state.get('gas_share', {}), state.get('flare_receipt', {}),
                                    state.get('gas_booking', {}), configs, flare)) is not None}


from .flare import flare_receipt

ACTIONS = {f.__name__.replace('_', '-'): f for f in (configure, observe, group, extract, repair, restore,
                                                     quota_config, booking_group, booking_cancel,
                                                     flare_receipt)}
RECEIPTS = {'extract', 'repair', 'flare-receipt'}
