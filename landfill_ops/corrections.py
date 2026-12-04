"""雨段向下更正的成组签认、来源保全与独立回执过账。

夜班发现雨段报高时，折算渗滤液往往已经由井泵入调蓄池，旧的
``liquid.reconcile`` 只从雨段记录位置（通常是井）扣减，水已泵走便留下
待核差额。本模块在保留旧入口的前提下，为“仍在调蓄池里、且按雨段来源
可辨认”的向下更正增加两张业务动作：

* ``liquid.correct-sign``：复核员一张更正单整单签认或整单退回。签认只
  登记更正义务、见证上限和一份可行安排草案，不搬水、不改库存。
* ``liquid.correct-post``：持签认时签发的独立回执一次过账，按过账当时
  实际可扣的池/来源把各段差额记入 ``correction:<类别>`` 更正位置。

关键约束由同一个精确分配求解器（Fraction 最大流）在签认、派车、装车、
过账四个时点执行：

* 每张仍在有效装车时段内的旧车单，其未装升数是所在池的硬需求，派车检查
  与实装选源都必须先保住这些量；
* 雨段差额只能从该雨段来源的池 lot（``rain:<雨段>``）出账，同池同类的
  其他来源不能替账；实际边容量同时受复核员见证上限和该 lot 余额限制；
* 一张更正单要么整张签下要么整张退回；已签收/已处理/已在车的水不在池
  余额内，不能填缺口；不取消旧派车单。

默认模式 ``flex`` 只担保整单可兑现，签认草案中的扣量边标记为
``planned``（可调整），过账时才确定实际边并标记 ``posted``；
``fixed`` 模式允许签认时把扣量位置锁为 ``locks``，锁量从其他决策的可用
供给中剔除，查询可区分已定与可调整位置。
"""
import collections
from fractions import Fraction

from .store import identity, q, qty, require

SHEET_KIND = 'correction_sheet'


# ---------------------------------------------------------------------------
# 精确最大流（容量为精确 Fraction）
# ---------------------------------------------------------------------------

class _Dinic:
    def __init__(self, n):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add_edge(self, u, v, capacity):
        cap = q(capacity)
        forward = {'to': v, 'rev': len(self.graph[v]), 'cap': cap, 'cap0': cap}
        backward = {'to': u, 'rev': len(self.graph[u]), 'cap': Fraction(0), 'cap0': Fraction(0)}
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def max_flow(self, source, sink, limit):
        total = Fraction(0)
        while total < limit:
            level = [-1] * self.n
            level[source] = 0
            queue = collections.deque([source])
            while queue:
                u = queue.popleft()
                for edge in self.graph[u]:
                    if edge['cap'] > 0 and level[edge['to']] < 0:
                        level[edge['to']] = level[u] + 1
                        queue.append(edge['to'])
            if level[sink] < 0:
                break
            it = [0] * self.n

            def dfs(u, pushed):
                if u == sink:
                    return pushed
                while it[u] < len(self.graph[u]):
                    edge = self.graph[u][it[u]]
                    if edge['cap'] > 0 and level[edge['to']] == level[u] + 1:
                        sent = dfs(edge['to'], min(pushed, edge['cap']))
                        if sent:
                            edge['cap'] -= sent
                            self.graph[edge['to']][edge['rev']]['cap'] += sent
                            return sent
                    it[u] += 1
                return Fraction(0)

            while total < limit:
                sent = dfs(source, limit - total)
                if not sent:
                    break
                total += sent
        return total


def solve_flow(lots, demands):
    """求全局分配。

    ``lots``: ``{(pool, origin): Fraction 可用升数}``（已扣除固定锁量）。
    ``demands``: ``[{'id': str, 'amount': Fraction,
                     'edges': [((pool, origin), edge_cap), ...]}]``。

    返回 ``(ok, assignment)``；``assignment[demand_id][lot_key] = 实际流量``。
    """
    lot_keys = list(lots)
    node_id = {'S': 0, 'T': 1}
    next_id = 2
    demand_nodes = {}
    for demand in demands:
        demand_nodes[demand['id']] = next_id
        next_id += 1
    lot_nodes = {key: next_id + i for i, key in enumerate(lot_keys)}
    dinic = _Dinic(next_id + len(lot_keys))
    for demand in demands:
        dinic.add_edge(node_id['S'], demand_nodes[demand['id']], demand['amount'])
    tracked = []
    for demand in demands:
        dnode = demand_nodes[demand['id']]
        for lot_key, edge_cap in demand['edges']:
            if lot_key not in lot_nodes:
                continue
            ref = dinic.add_edge(dnode, lot_nodes[lot_key], edge_cap)
            tracked.append((demand['id'], lot_key, ref))
    for key, capacity in lots.items():
        if capacity > 0:
            dinic.add_edge(lot_nodes[key], node_id['T'], capacity)
    total_demand = sum((q(d['amount']) for d in demands), Fraction(0))
    flow = dinic.max_flow(node_id['S'], node_id['T'], total_demand)
    assignment = {d['id']: {} for d in demands}
    for demand_id, lot_key, ref in tracked:
        used = ref['cap0'] - ref['cap']
        if used > 0:
            assignment[demand_id][lot_key] = used
    return flow == total_demand, assignment, flow, total_demand


# ---------------------------------------------------------------------------
# 台账上下文
# ---------------------------------------------------------------------------

def signed_sheets(tx):
    return {sid: sheet for sid, sheet in tx.all(SHEET_KIND).items()
            if sheet.get('state') == 'signed'}


def pool_balances(tx):
    """返回 ``balances[(pool, origin)]``、池总升数与类别。"""
    balances, totals, categories = {}, {}, {}
    for key, pos in tx.all('position').items():
        if not key.startswith('pool:'):
            continue
        pool = key.split(':', 1)[1]
        totals[pool] = q(pos['liters'])
        categories[pool] = pos['category']
        for origin, balance in pos.get('lots', {}).items():
            balances[(pool, origin)] = q(balance)
    return balances, totals, categories


def loadable_trips(tx, now, proposed=None):
    """仍在有效装车时段内、尚有未装量的 loading 车单。"""
    trips = []
    for tid, trip in tx.all('trip').items():
        if trip.get('state') != 'loading':
            continue
        remaining = q(trip.get('remaining', 0))
        if remaining <= 0:
            continue
        if trip.get('start') <= now <= trip.get('end'):
            trips.append({'id': tid, 'pool': trip['pool'], 'remaining': remaining})
    if proposed is not None:
        trips.append(proposed)
    return trips


def collect_locks(sheets):
    locks = collections.defaultdict(Fraction)
    for sheet in sheets.values():
        if sheet.get('allocation_mode') == 'fixed':
            for edge in sheet.get('locks', []):
                locks[(edge['pool'], 'rain:' + edge['rain'])] += q(edge['liters'])
    return dict(locks)


def build_model(tx, now, proposed=None, new_sheet=None):
    """构造一次决策所需的供给/需求模型。

    固定模式更正单的锁量从 lot 可用供给中剔除（其差额不再作为需求）；
    弹性更正单按行给出“仅本雨段来源 + 见证上限”的边需求。
    """
    balances, totals, categories = pool_balances(tx)
    sheets = signed_sheets(tx)
    locks = collect_locks(sheets)
    if new_sheet is not None and new_sheet.get('allocation_mode') == 'fixed':
        for edge in new_sheet['locks']:
            key = (edge['pool'], 'rain:' + edge['rain'])
            locks[key] = locks.get(key, Fraction(0)) + q(edge['liters'])

    lots = {}
    for key, balance in balances.items():
        lots[key] = balance - locks.get(key, Fraction(0))

    demands = []
    for trip in loadable_trips(tx, now, proposed):
        edges = [(key, trip['remaining']) for key in lots if key[0] == trip['pool']]
        demands.append({'id': 'trip:' + trip['id'], 'kind': 'trip',
                        'amount': trip['remaining'], 'edges': edges})

    def add_line_demand(sheet_id, line):
        rain = line['rain']
        amount = q(line['reduction'])
        edges = []
        for pool, cap in line['caps'].items():
            key = (pool, 'rain:' + rain)
            if key in lots:
                edges.append((key, min(q(cap), max(lots[key], Fraction(0)))))
        demands.append({'id': f'line:{sheet_id}:{rain}', 'kind': 'line',
                        'sheet': sheet_id, 'rain': rain, 'amount': amount, 'edges': edges})

    for sid, sheet in sheets.items():
        if sheet.get('allocation_mode') == 'fixed':
            continue
        for line in sheet['lines']:
            add_line_demand(sid, line)
    if new_sheet is not None and new_sheet.get('allocation_mode') != 'fixed':
        for line in new_sheet['lines']:
            add_line_demand(new_sheet['id'], line)

    negative = [key for key, value in lots.items() if value < 0]
    return {
        'lots': lots, 'demands': demands, 'locks': locks, 'balances': balances,
        'totals': totals, 'categories': categories, 'sheets': sheets,
        'negative_locks': negative,
    }


def solve_context(tx, now, proposed=None, new_sheet=None):
    model = build_model(tx, now, proposed, new_sheet)
    if model['negative_locks']:
        return False, {}, model
    ok, assignment, flow, total = solve_flow(model['lots'], model['demands'])
    model['flow'] = flow
    model['total_demand'] = total
    return ok, assignment, model


def shortfalls(assignment, model):
    result = []
    for demand in model['demands']:
        used = sum(assignment.get(demand['id'], {}).values(), Fraction(0))
        if used < demand['amount']:
            result.append({'demand': demand['id'], 'required': str(demand['amount']),
                           'covered': str(used)})
    return result


# ---------------------------------------------------------------------------
# 证据失效：雨段依据被替换或覆盖重算改变应减量时，旧单整张失效
# ---------------------------------------------------------------------------

def void_sheets_for_rain(tx, rain_id, reason):
    for sid, sheet in tx.all(SHEET_KIND).items():
        if sheet.get('state') != 'signed':
            continue
        if any(line['rain'] == rain_id for line in sheet.get('lines', [])):
            tx.put(SHEET_KIND, sid, {**sheet, 'state': 'void', 'void_reason': reason,
                                     'void_at': tx.at, 'void_seq': tx.seq})


# ---------------------------------------------------------------------------
# 动作一：成组签认
# ---------------------------------------------------------------------------

def _parse_lines(tx, raw_lines):
    require(isinstance(raw_lines, list) and raw_lines, 'correction_lines_required')
    parsed = []
    for raw in raw_lines:
        require(isinstance(raw, dict), 'invalid_correction_line')
        rain_id = identity(raw['rain'])
        witness = identity(raw.get('witness') or 'reviewer-witness')
        rain = tx.get('rain', rain_id)
        diff = tx.get('rain_difference', rain_id)
        require(diff is not None and diff.get('state') == 'pending'
                and diff.get('revised') is not None,
                'correction_basis_not_pending', rain=rain_id)
        credited = q(diff.get('credited') or 0)
        revised = q(diff['revised'])
        reduction = credited - revised
        require(reduction > 0, 'correction_not_downward', rain=rain_id,
                credited=str(credited), revised=str(revised))
        rain_place = tx.get('position', rain['position'])
        caps = {}
        for pool, cap in (raw.get('caps') or {}).items():
            pool_id = identity(pool)
            pool_pos = tx.get('position', 'pool:' + pool_id)
            require(pool_pos['category'] == rain_place['category'],
                    'liquid_category_mismatch', rain=rain_id, pool=pool_id)
            amount = qty(cap)
            require(amount > 0, 'invalid_witness_cap', rain=rain_id, pool=pool_id)
            caps[pool_id] = amount
        require(caps, 'correction_caps_required', rain=rain_id)
        parsed.append({
            'rain': rain_id, 'witness': witness,
            'reduction': str(reduction),
            'basis_evidence': rain['evidence'],
            'basis_credited': str(credited), 'basis_revised': str(revised),
            'caps': {pool: str(amount) for pool, amount in caps.items()},
        })
    return parsed


def correct_sign(tx, d):
    sheet_id = identity(d['id'])
    require(tx.get(SHEET_KIND, sheet_id, optional=True) is None,
            'duplicate_entity', object=SHEET_KIND + ':' + sheet_id)
    mode = d.get('allocation_mode', 'flex')
    require(mode in ('flex', 'fixed'), 'invalid_allocation_mode')
    now = tx.at
    lines = _parse_lines(tx, d.get('lines'))

    for sid, sheet in signed_sheets(tx).items():
        covered = {line['rain'] for line in sheet['lines']}
        for line in lines:
            require(line['rain'] not in covered, 'correction_sheet_overlap',
                    rain=line['rain'], sheet=sid)

    locks = []
    if mode == 'fixed':
        raw_allocs = d.get('allocations')
        require(isinstance(raw_allocs, list) and raw_allocs, 'fixed_allocations_required')
        totals = collections.defaultdict(Fraction)
        by_line = {line['rain']: line for line in lines}
        for raw in raw_allocs:
            require(isinstance(raw, dict), 'invalid_allocation')
            rain_id = identity(raw['rain'])
            pool_id = identity(raw['pool'])
            liters = qty(raw['liters'], True)
            require(liters > 0, 'invalid_allocation')
            line = by_line.get(rain_id)
            require(line is not None, 'allocation_line_unknown', rain=rain_id)
            require(pool_id in line['caps'], 'allocation_outside_caps',
                    rain=rain_id, pool=pool_id)
            require(liters <= q(line['caps'][pool_id]), 'allocation_exceeds_witness_cap',
                    rain=rain_id, pool=pool_id)
            tx.get('position', 'pool:' + pool_id)
            locks.append({'rain': rain_id, 'pool': pool_id, 'liters': str(liters)})
            totals[rain_id] += liters
        for line in lines:
            require(totals[line['rain']] == q(line['reduction']), 'allocation_sum_mismatch',
                    rain=line['rain'], expected=line['reduction'],
                    allocated=str(totals[line['rain']]))

    candidate = {'id': sheet_id, 'allocation_mode': mode, 'lines': lines, 'locks': locks}
    ok, assignment, model = solve_context(tx, now, new_sheet=candidate)
    require(ok, 'correction_arrangement_unfeasible',
            shortfalls=shortfalls(assignment, model))

    plan = []
    if mode == 'fixed':
        plan = [{'rain': edge['rain'], 'pool': edge['pool'], 'liters': edge['liters'],
                 'state': 'fixed', 'adjustable': False} for edge in locks]
    else:
        for line in lines:
            demand_id = f'line:{sheet_id}:{line["rain"]}'
            flows = assignment.get(demand_id, {})
            for lot_key in sorted(flows, key=lambda key: (key[0], key[1])):
                flow = flows[lot_key]
                if flow > 0:
                    plan.append({'rain': line['rain'], 'pool': lot_key[0],
                                 'liters': str(flow), 'state': 'planned',
                                 'adjustable': True})

    trip_reservations = []
    for trip in loadable_trips(tx, now):
        flows = assignment.get('trip:' + trip['id'], {})
        sources = {lot_key[1]: str(flow) for lot_key, flow in flows.items()
                   if lot_key[0] == trip['pool'] and flow > 0}
        if sources:
            trip_reservations.append({'trip': trip['id'], 'pool': trip['pool'],
                                      'unloaded': str(trip['remaining']), 'sources': sources})

    sheet = {
        'id': sheet_id,
        'state': 'signed',
        'allocation_mode': mode,
        'reviewer': identity(d.get('reviewer', 'night-reviewer')),
        'signed_at': now,
        'sign_seq': tx.seq,
        'lines': lines,
        'locks': locks,
        'plan': plan,
        'trip_plan': trip_reservations,
        'posted_edges': [],
    }
    tx.put(SHEET_KIND, sheet_id, sheet, new=True)
    return {
        'object': sheet_id,
        'state': 'signed',
        'allocation_mode': mode,
        'plan': plan,
        'trip_reservations': trip_reservations,
        'lines': [{'rain': line['rain'], 'reduction': line['reduction'],
                   'caps': line['caps'], 'basis_evidence': line['basis_evidence']}
                  for line in lines],
    }


# ---------------------------------------------------------------------------
# 动作二：独立回执一次过账
# ---------------------------------------------------------------------------

def _verify_basis(tx, sheet):
    for line in sheet['lines']:
        rain_id = line['rain']
        rain = tx.get('rain', rain_id)
        require(rain.get('evidence') == line['basis_evidence'],
                'correction_basis_superseded', rain=rain_id)
        diff = tx.get('rain_difference', rain_id)
        require(diff is not None and diff.get('state') == 'pending',
                'correction_basis_resolved', rain=rain_id)
        reduction = q(diff.get('credited') or 0) - q(diff['revised'])
        require(reduction > 0 and reduction == q(line['reduction']),
                'correction_amount_changed', rain=rain_id,
                expected=line['reduction'], current=str(reduction))


def _post_edges_for(tx, sheet):
    """返回本次过账实际执行的 ``[(rain, pool, liters)]``。"""
    if sheet.get('allocation_mode') == 'fixed':
        # 固定边也要按过账当时的真实余额与全局可兑现性复核。
        ok, assignment, context = solve_context(tx, tx.at)
        require(ok, 'correction_arrangement_unfeasible',
                shortfalls=shortfalls(assignment, context))
        for edge in sheet['locks']:
            key = (edge['pool'], 'rain:' + edge['rain'])
            available = context['balances'].get(key, Fraction(0))
            require(q(edge['liters']) <= available, 'correction_source_moved',
                    rain=edge['rain'], pool=edge['pool'], liters=edge['liters'],
                    available=str(available))
        return [(edge['rain'], edge['pool'], q(edge['liters'])) for edge in sheet['locks']]

    ok, assignment, model = solve_context(tx, tx.at)
    require(ok, 'correction_arrangement_unfeasible',
            shortfalls=shortfalls(assignment, model))
    edges = []
    for line in sheet['lines']:
        demand_id = f'line:{sheet["id"]}:{line["rain"]}'
        for lot_key, flow in assignment.get(demand_id, {}).items():
            if flow > 0:
                edges.append((line['rain'], lot_key[0], flow))
    for line in sheet['lines']:
        total = sum((amount for rain, _, amount in edges if rain == line['rain']), Fraction(0))
        require(total == q(line['reduction']), 'correction_post_allocation_gap',
                rain=line['rain'], expected=line['reduction'], covered=str(total))
    return edges


def correct_post(tx, d):
    from .liquid import move, pending, position, refresh

    sheet_id = identity(d['id'])
    sheet = tx.get(SHEET_KIND, sheet_id)
    if sheet['state'] == 'posted':
        return {'object': sheet_id, 'state': 'posted', 'idempotent': True,
                'post_receipt': sheet.get('post_receipt'),
                'posted_edges': sheet.get('posted_edges', [])}
    require(sheet['state'] == 'signed', 'correction_sheet_void',
            reason=sheet.get('void_reason') or 'sheet_not_signed')

    _verify_basis(tx, sheet)
    edges = _post_edges_for(tx, sheet)

    posted_edges = []
    for rain_id, pool, amount in edges:
        pool_pos = tx.get('position', 'pool:' + pool)
        category = pool_pos['category']
        target = 'correction:' + category
        if tx.get('position', target, optional=True) is None:
            position(tx, target, category)
        move(tx, 'pool:' + pool, target, amount, 'rain:' + rain_id)
        posted_edges.append({'rain': rain_id, 'pool': pool, 'liters': str(amount),
                            'state': 'posted'})

    for line in sheet['lines']:
        rain_id = line['rain']
        rain = tx.get('rain', rain_id)
        diff = tx.get('rain_difference', rain_id)
        revised = q(diff['revised'])
        tx.put('rain', rain_id, {**rain, 'credited': str(revised)})
        tx.put('rain_difference', rain_id, {**diff, 'state': 'resolved',
                                             'witness': d['receipt'],
                                             'correction_sheet': sheet_id})
        pending(tx, diff['well'], 'difference:' + rain_id, False)
        refresh(tx, 'well:' + diff['well'])

    tx.put(SHEET_KIND, sheet_id, {**sheet, 'state': 'posted', 'posted_at': tx.at,
                                  'post_seq': tx.seq, 'post_receipt': d['receipt'],
                                  'posted_edges': posted_edges})
    return {'object': sheet_id, 'state': 'posted', 'allocation_mode': sheet.get('allocation_mode'),
            'posted_edges': posted_edges, 'post_receipt': d['receipt']}


# ---------------------------------------------------------------------------
# 派车 / 装车集成
# ---------------------------------------------------------------------------

def ensure_dispatch_capacity(tx, pool, liters, now):
    """派车检查：新增车单加入后，全部已签更正单与旧车单仍可整体兑现。"""
    proposed = {'id': '__proposed__', 'pool': pool, 'remaining': q(liters)}
    ok, assignment, model = solve_context(tx, now, proposed=proposed)
    require(ok, 'correction_arrangement_unfeasible', pool=pool, liters=str(q(liters)),
            shortfalls=shortfalls(assignment, model))


def load_slices(tx, trip, amount):
    """为一次实装选择池内来源分片；没有任何已签更正单时返回 None 走原 FIFO。"""
    if not signed_sheets(tx):
        return None
    ok, assignment, model = solve_context(tx, tx.at)
    require(ok, 'correction_arrangement_unfeasible', trip=trip['id'],
            shortfalls=shortfalls(assignment, model))
    flows = assignment.get('trip:' + trip['id'], {})
    pos = tx.get('position', 'pool:' + trip['pool'])
    order = list(pos.get('lots', {}).keys())

    items = [(lot_key, flow) for lot_key, flow in flows.items()
             if lot_key[0] == trip['pool'] and flow > 0]

    def rank(item):
        origin = item[0][1]
        return order.index(origin) if origin in order else len(order) + 1

    items.sort(key=rank)
    slices = []
    remaining = q(amount)
    for lot_key, flow in items:
        if remaining <= 0:
            break
        take = min(remaining, flow)
        if take > 0:
            slices.append((lot_key[1], take))
            remaining -= take
    require(remaining == 0, 'correction_load_source_gap', trip=trip['id'],
            liters=str(q(amount)), uncovered=str(remaining))
    return slices
