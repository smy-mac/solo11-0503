"""成组总表读数：整组受理、来源归属试算与结清冻结。

默认做法（本仓库只实现这一种）：

* ``gas.meter-group`` 确认的是“总表在稳定段内烧了多少”这一燃烧事实，
  整组原子入账，并立即占住火炬窗口的燃烧上限；
* 读数携带现场给出的候选抽采份额，但入账时**不**把分摊写成逐井核销。
  归属在结清（``gas.meter-settle``）之前始终可调整，系统只用精确流
  求一个“所有已确认读数仍能足量落到候选份额”的可行安排作为试算；
* 只要窗口里还有未冻结的读数组，原有 ``gas.flare-receipt`` 的具名燃烧
  与未燃回执就按全局可行性裁决：新回执是一份固定的逐来源核销，
  必须在所有已确认读数仍可兑现的前提下才受理，不能拿某次试算的
  剩余量直接拒绝；
* ``gas.meter-settle`` 把归属冻结到每条读数及其份额，并把冻结量作为
  逐来源销账扣减份额余额；重复办理返回同一冻结结果，不重复扣气。
  冻结之后的具名回执走原有余额校验，分摊不再挪动。

没有总表账的旧窗口（不存在 ``meter_group`` 实体）完全走
``flare.py`` 的原流程。
"""
from collections import defaultdict, deque
from fractions import Fraction

from .store import identity, q, qty, require, utc


# ---------------------------------------------------------------------------
# 精确、可分流的二分可行性流
# ---------------------------------------------------------------------------

class _Edge:
    __slots__ = ('to', 'rev', 'cap', 'init')

    def __init__(self, to, rev, cap):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.init = cap


def _add_edge(graph, u, v, cap):
    forward = _Edge(v, len(graph[v]), cap)
    backward = _Edge(u, len(graph[u]), Fraction(0))
    graph[u].append(forward)
    graph[v].append(backward)
    return forward


def max_flow_feasible(demands, capacities):
    """判断需求能否分流落到候选份额。

    ``demands`` 为 ``(demand_id, amount: Fraction, candidates: list[str])``；
    ``capacities`` 为 ``{share_id: Fraction}``（份额扣除既有逐来源核销后的
    可用余额）。数量全部使用 Fraction 精确运算。

    返回 ``(ok, assignment)``，其中 ``assignment[demand_id]`` 为
    ``{share_id: Fraction}`` 的净分流；``ok`` 为真时每份需求都被足量满足。
    """
    demands = list(demands)
    demand_ids = [item[0] for item in demands]
    share_ids = sorted(capacities)
    share_index = {sid: 1 + len(demands) + i for i, sid in enumerate(share_ids)}
    source = 0
    sink = 1 + len(demands) + len(share_ids)
    graph = [[] for _ in range(sink + 1)]

    demand_edges = {}
    for di, (did, amount, candidates) in enumerate(demands):
        dnode = 1 + di
        _add_edge(graph, source, dnode, amount)
        edges = []
        for sid in candidates:
            snode = share_index.get(sid)
            if snode is None:
                # 候选份额理论上必在窗口份额表内；缺余额节点时按零容量处理。
                snode = sink  # 不会有容量，边无法通过
            edge = _add_edge(graph, dnode, snode, amount)
            edges.append((sid, edge))
        demand_edges[did] = edges
    for sid in share_ids:
        _add_edge(graph, share_index[sid], sink, capacities[sid])

    total = sum((item[1] for item in demands), Fraction(0))
    flow = Fraction(0)
    while True:
        parent_node = [-1] * len(graph)
        parent_edge = [None] * len(graph)
        parent_node[source] = source
        queue = deque([source])
        while queue and parent_node[sink] == -1:
            u = queue.popleft()
            for ei, edge in enumerate(graph[u]):
                if edge.cap > 0 and parent_node[edge.to] == -1:
                    parent_node[edge.to] = u
                    parent_edge[edge.to] = (u, ei)
                    queue.append(edge.to)
        if parent_node[sink] == -1:
            break
        augment = None
        node = sink
        while node != source:
            u, ei = parent_edge[node]
            cap = graph[u][ei].cap
            augment = cap if augment is None else min(augment, cap)
            node = u
        node = sink
        while node != source:
            u, ei = parent_edge[node]
            edge = graph[u][ei]
            edge.cap -= augment
            graph[node][edge.rev].cap += augment
            node = u
        flow += augment

    assignment = {}
    for did, edges in demand_edges.items():
        parts = {}
        for sid, edge in edges:
            net = edge.init - edge.cap
            if net > 0:
                parts[sid] = net
        assignment[did] = parts
    return flow == total and total >= 0, assignment


# ---------------------------------------------------------------------------
# 窗口状态汇总
# ---------------------------------------------------------------------------

def window_key(flare, window):
    return flare + ':' + window


def share_capacities(tx, flare, window):
    """窗口内各抽采份额扣除既有逐来源核销（具名回执 + 已冻结分摊）后的余额。"""
    caps = {}
    for sid, share in tx.all('gas_share').items():
        if share['flare'] == flare and share['window'] == window:
            caps[sid] = q(share['remaining'])
    return caps


def open_group_demands(tx, flare, window, exclude_group=None):
    """所有尚未结清（归属仍可调整）的读数组产生的灵活燃烧需求。"""
    demands = []
    for gid, group in tx.all('meter_group').items():
        if group['flare'] != flare or group['window'] != window:
            continue
        if group.get('state') == 'settled':
            continue
        if exclude_group is not None and gid == exclude_group:
            continue
        for rid in group['readings']:
            reading = tx.get('meter_reading', rid)
            demands.append((rid, q(reading['sl']), list(reading['candidates'])))
    return demands


def assert_window_feasible(tx, flare, window, extra=(), fixed=None):
    """校验“所有未冻结读数 + 可选新读数 + 可选新具名核销”可同时兑现。

    ``extra`` 为待入账的新读数 dict 列表，字段 ``id/sl/candidates``；
    ``fixed`` 为 ``(share_id, amount)``，表示一张尚未落账的具名燃烧或
    未燃回执，作为该份额上的固定扣减。不可行时抛 ``Rejected``。
    """
    caps = share_capacities(tx, flare, window)
    demands = open_group_demands(tx, flare, window)
    demands.extend((item['id'], item['sl'], item['candidates']) for item in extra)
    if fixed is not None:
        sid, amount = fixed
        caps[sid] = caps.get(sid, Fraction(0)) - amount
        require(caps[sid] >= 0, 'gas_source_exhausted', share=sid,
                balance=str(caps.get(sid, Fraction(0)) + amount), requested=str(amount))
    ok, assignment = max_flow_feasible(demands, caps)
    require(ok, 'meter_attribution_infeasible', flare=flare, window=window)
    return assignment


def check_named_receipt(tx, flare, window, share_id, amount):
    """原火炬回执入口的余额裁决。

    窗口存在未冻结总表账时改用全局可行性（新回执是固定核销）；
    否则保持原有“单份额余额足够”的旧流程。
    """
    if not open_group_demands(tx, flare, window):
        share = tx.get('gas_share', share_id)
        require(amount <= q(share['remaining']), 'gas_source_exhausted', share=share_id)
        return
    assert_window_feasible(tx, flare, window, fixed=(share_id, amount))


# ---------------------------------------------------------------------------
# gas.meter-group：成组总表读数受理
# ---------------------------------------------------------------------------

def _normalize_reading(item, seen_identities):
    rid = identity(item['receipt'])
    require(rid not in seen_identities, 'duplicate_meter_reading', receipt=rid)
    seen_identities.add(rid)
    measured_at = utc(item['at'])
    amount = qty(item['sl'], True)
    interval_id = identity(item['interval'])
    raw_candidates = item.get('candidates')
    require(isinstance(raw_candidates, list) and raw_candidates, 'invalid_payload', receipt=rid)
    candidates = []
    for candidate in raw_candidates:
        cid = identity(candidate)
        require(cid not in candidates, 'duplicate_candidate', receipt=rid, share=cid)
        candidates.append(cid)
    return {
        'id': rid, 'at': measured_at, 'sl': amount,
        'interval': interval_id, 'candidates': candidates,
    }


def meter_group(tx, d):
    flare = identity(d['flare'])
    window = identity(d['window'])
    gid = identity(d['id'])
    tx.get('flare', flare)
    require(tx.get('meter_group', gid, optional=True) is None, 'meter_group_exists', object=gid)
    raw_readings = d.get('readings')
    require(isinstance(raw_readings, list) and raw_readings, 'invalid_payload')

    session_key = window_key(flare, window)
    session = tx.get('flare_window', session_key, optional=True)
    require(session is not None, 'flare_window_missing', object=session_key)
    asset = tx.get('flare', flare)

    readings = []
    seen = set()
    total = Fraction(0)
    for item in raw_readings:
        reading = _normalize_reading(item, seen)
        rid = reading['id']

        # 计量身份全局唯一：换组号重送也不能再次入账同一批表读数。
        require(tx.get('meter_reading', rid, optional=True) is None,
                'meter_identity_used', receipt=rid)

        # 候选清单必须是已入账的实际抽采份额，且火炬、窗口、时刻相符。
        for cid in reading['candidates']:
            share = tx.get('gas_share', cid)
            require(share['flare'] == flare and share['window'] == window,
                    'wrong_gas_source', share=cid)
            require(utc(share['at']) <= reading['at'], 'extraction_after_reading',
                    share=cid, extraction_at=share['at'], reading_at=reading['at'])

        # 只认稳定段内的实测；熄火时刻（段 end）本身不算在段内。
        interval = next((row for row in session.get('intervals', [])
                         if row.get('id') == reading['interval']), None)
        require(interval is not None, 'stable_interval_missing',
                interval=reading['interval'], receipt=rid)
        start = utc(interval['start'])
        end = utc(interval['end']) if interval.get('end') else None
        require(start <= reading['at'] and (end is None or reading['at'] < end),
                'outside_stable_interval', receipt=rid, interval=reading['interval'],
                start=start, end=end, at=reading['at'])

        readings.append(reading)
        total += reading['sl']

    # 窗口燃烧上限同时计入总表读数与原有具名燃烧（session.burned 已含两者）。
    burned_now = q(session.get('burned', 0))
    require(burned_now + total <= q(asset['capacity']), 'flare_capacity',
            flare=flare, window=window, used=str(burned_now + total),
            capacity=str(asset['capacity']))

    # 组内每条读数都要能足量落到候选来源；并与既往未冻结读数联合可行。
    assert_window_feasible(tx, flare, window, extra=readings)

    # 全部查验通过后才落账；任一 Rejected 都会由 Store 的 savepoint 整组回滚。
    tx.put('meter_group', gid, {
        'id': gid, 'flare': flare, 'window': window, 'request': d['request'],
        'at': tx.at, 'seq': tx.seq, 'readings': [r['id'] for r in readings],
        'total': str(total), 'state': 'open', 'settlement': None,
    }, new=True)
    for reading in readings:
        tx.put('meter_reading', reading['id'], {
            'receipt': reading['id'], 'group': gid, 'flare': flare, 'window': window,
            'at': reading['at'], 'interval': reading['interval'],
            'sl': str(reading['sl']), 'candidates': reading['candidates'], 'seq': tx.seq,
        }, new=True)

    session['burned'] = burned_now + total
    session['meter_burned'] = q(session.get('meter_burned', 0)) + total
    session.setdefault('meter_groups', []).append(gid)
    tx.put('flare_window', session_key, session)

    return {'object': gid, 'state': 'accepted', 'readings': len(readings),
            'total': str(total), 'window': session_key,
            'burned_total': str(q(session['burned']))}


# ---------------------------------------------------------------------------
# gas.meter-settle：把来源归属冻结到每条读数及其份额
# ---------------------------------------------------------------------------

def _normalized_plan(readings, provided):
    """把请求中的 allocations 规范化为 {reading_id: [(share_id, Fraction)]}。"""
    require(isinstance(provided, dict), 'invalid_payload')
    plan = {}
    for rid, raw_lines in provided.items():
        require(rid in readings, 'meter_reading_unknown', reading=rid)
        reading = readings[rid]
        require(isinstance(raw_lines, list) and raw_lines, 'invalid_payload', reading=rid)
        parsed, subtotal, seen_shares = [], Fraction(0), set()
        for line in raw_lines:
            sid = identity(line['share'])
            amount = qty(line['sl'], True)
            require(sid in reading['candidates'], 'candidate_mismatch', reading=rid, share=sid)
            require(sid not in seen_shares, 'duplicate_allocation_line', reading=rid, share=sid)
            seen_shares.add(sid)
            parsed.append((sid, amount))
            subtotal += amount
        require(subtotal == q(reading['sl']), 'allocation_amount_mismatch', reading=rid,
                expected=str(reading['sl']), got=str(subtotal))
        plan[rid] = parsed
    require(set(plan) == set(readings), 'allocation_readings_incomplete',
            missing=[rid for rid in readings if rid not in plan])
    return plan


def _plan_lines(plan):
    return {rid: [{'share': sid, 'sl': str(amount)} for sid, amount in lines]
            for rid, lines in plan.items()}


def _same_frozen_plan(provided, frozen_lines):
    try:
        normalized = {}
        for rid, raw_lines in provided.items():
            normalized[rid] = sorted(
                ((identity(line['share']), qty(line['sl'], True)) for line in raw_lines),
                key=lambda item: item[0])
        frozen = {rid: sorted(((line['share'], q(line['sl'])) for line in lines),
                              key=lambda item: item[0])
                  for rid, lines in frozen_lines.items()}
        return normalized == frozen
    except (ValueError, KeyError, TypeError):
        return False


def meter_settle(tx, d):
    gid = identity(d['group'])
    group = tx.get('meter_group', gid)
    flare, window = group['flare'], group['window']

    if group.get('state') == 'settled':
        provided = d.get('allocations')
        if provided is not None and not _same_frozen_plan(provided, group['settlement']['lines']):
            require(False, 'meter_settled', object=gid,
                    note='该读数组已结清冻结，不能更改分摊')
        return {'object': gid, 'state': 'settled', 'repeated': True,
                'settlement': group['settlement'], 'allocations': group['settlement']['lines']}

    readings = {rid: tx.get('meter_reading', rid) for rid in group['readings']}
    provided = d.get('allocations')

    if provided is None:
        # 值班员不指定分摊：求当前窗口全部未冻结读数的可行流，取本组边上的净流。
        demands = open_group_demands(tx, flare, window)
        caps = share_capacities(tx, flare, window)
        ok, assignment = max_flow_feasible(demands, caps)
        require(ok, 'meter_attribution_infeasible', object=gid)
        plan = {}
        for rid in group['readings']:
            parts = assignment.get(rid, {})
            require(sum(parts.values(), Fraction(0)) == q(readings[rid]['sl']),
                    'meter_attribution_infeasible', reading=rid)
            plan[rid] = sorted(parts.items(), key=lambda item: item[0])
        mode = 'auto'
    else:
        plan = _normalized_plan(readings, provided)
        caps = share_capacities(tx, flare, window)
        used = defaultdict(Fraction)
        for lines in plan.values():
            for sid, amount in lines:
                used[sid] += amount
        for sid, used_amount in used.items():
            require(used_amount <= caps.get(sid, Fraction(0)), 'gas_source_exhausted',
                    share=sid, used=str(used_amount), balance=str(caps.get(sid, Fraction(0))))
            caps[sid] -= used_amount
        # 本组冻结后，窗口里其他未冻结读数仍须全部可兑现。
        others = open_group_demands(tx, flare, window, exclude_group=gid)
        ok, _ = max_flow_feasible(others, caps)
        require(ok, 'meter_attribution_infeasible', object=gid)
        mode = 'provided'

    lines = _plan_lines(plan)
    settlement = {'seq': tx.seq, 'at': tx.at, 'request': d['request'],
                  'mode': mode, 'lines': lines}
    tx.put('meter_group', gid, {**group, 'state': 'settled', 'settlement': settlement})

    # 冻结量成为已成立的逐来源销账：增加份额 burned 并扣减余额。
    totals = defaultdict(Fraction)
    for group_lines in lines.values():
        for line in group_lines:
            totals[line['share']] += q(line['sl'])
    for sid, amount in sorted(totals.items()):
        share = tx.get('gas_share', sid)
        remaining = q(share['remaining']) - amount
        require(remaining >= 0, 'gas_source_exhausted', share=sid)
        tx.put('gas_share', sid, {**share,
                                  'burned': q(share['burned']) + amount,
                                  'remaining': remaining})

    return {'object': gid, 'state': 'settled', 'settlement': settlement,
            'allocations': lines,
            'share_totals': {sid: str(amount) for sid, amount in sorted(totals.items())}}
