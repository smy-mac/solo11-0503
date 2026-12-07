"""成组复测：共享控制网误差约束、精确可行域求解与整组落界。

一组复测用一个可引用的身份（``survey_group`` 实体）登记。申报包含：

* 受影响分面的有序层界，每个端点是毫米定值或 ``base ± 控制点误差``；
* 具名控制点的有限误差区间；
* 控制点之间的差值等式约束。

同名误差在整组内只有一个取值。求解器只用 :class:`Fraction` 做精确线性
代数（高斯消元 + 多面体顶点枚举），并叠加原有的层界连续与厚度严格为正
条件。有解但层界尚未唯一时保留正式层界，只保存这组仍适用的约束；补测
只能收窄约束，全部层界唯一时一次写入正式层界并交回既有规则复核。

待核期间默认采用「保留支路占额并暂停兑现」：气井进入 ``pending`` 模式，
原授权不关闭、剩余额度仍计入支路占用，但抽采与新签额度被拦下。
"""
from itertools import combinations
from fractions import Fraction

from .store import identity, number, q, require

# ---------------------------------------------------------------------------
# 层界表达式：c + Σ coef[name] * error[name]，单位 mm
# ---------------------------------------------------------------------------


def parse_expr(value):
    """把请求里的层界端点解析成规范表达式。

    定值给整数/十进制字符串；误差表达式给
    ``{"base": 1000, "error": "x", "sign": 1}``，sign 取 +1/-1。
    """
    if isinstance(value, dict):
        require('base' in value and 'error' in value, 'invalid_bound_expression')
        name = identity(value['error'])
        sign = value.get('sign', 1)
        require(sign in (1, -1), 'invalid_bound_sign')
        return {'c': number(value['base']), 'coef': {name: Fraction(sign)}}
    return {'c': number(value), 'coef': {}}


def expr_json(expr):
    return {'c': str(expr['c']), 'coef': {k: str(v) for k, v in sorted(expr['coef'].items()) if v}}


def expr_from_json(doc):
    return {'c': Fraction(doc['c']),
            'coef': {k: Fraction(v) for k, v in doc.get('coef', {}).items() if Fraction(v)}}


def const_expr(value):
    return {'c': number(value) if not isinstance(value, Fraction) else value, 'coef': {}}


def add_expr(*exprs):
    coef = {}
    c = Fraction(0)
    for expr in exprs:
        c += expr['c']
        for name, value in expr['coef'].items():
            coef[name] = coef.get(name, Fraction(0)) + value
    return {'c': c, 'coef': {k: v for k, v in coef.items() if v}}


def sub_expr(left, right):
    return add_expr(left, _neg_expr(right))


def _neg_expr(expr):
    return {'c': -expr['c'], 'coef': {k: -v for k, v in expr['coef'].items()}}


def expr_value(expr, assignment):
    total = expr['c']
    for name, coef in expr['coef'].items():
        total += coef * q(assignment[name])
    return total


def parse_interval(value):
    if isinstance(value, dict):
        lo = value.get('low', value.get('min'))
        hi = value.get('high', value.get('max'))
        require(lo is not None and hi is not None, 'invalid_error_interval')
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        lo, hi = value
    else:
        raise ValueError('误差区间须为 [low, high] 或 {"low":..,"high":..}')
    lo, hi = number(lo), number(hi)
    require(lo <= hi, 'invalid_error_interval')
    return lo, hi


# ---------------------------------------------------------------------------
# 精确线性可行域
# ---------------------------------------------------------------------------


def _solve_square(matrix, rhs):
    """解 n×n 线性方程组（Fraction）；奇异返回 None。"""
    n = len(matrix)
    aug = [list(matrix[i]) + [rhs[i]] for i in range(n)]
    for col in range(n):
        pivot = next((r for r in range(col, n) if aug[r][col] != 0), None)
        if pivot is None:
            return None
        aug[col], aug[pivot] = aug[pivot], aug[col]
        pv = aug[col][col]
        aug[col] = [x / pv for x in aug[col]]
        for r in range(n):
            if r != col and aug[r][col] != 0:
                factor = aug[r][col]
                aug[r] = [a - factor * b for a, b in zip(aug[r], aug[col])]
    return [aug[i][n] for i in range(n)]


def _rref(rows, n):
    """高斯-若尔当消元。返回 (rref_rows, pivot_cols)；等式矛盾返回 None。"""
    mat = [list(row) for row in rows]
    m = len(mat)
    pivot_cols = []
    r = 0
    for col in range(n):
        pivot = next((i for i in range(r, m) if mat[i][col] != 0), None)
        if pivot is None:
            continue
        mat[r], mat[pivot] = mat[pivot], mat[r]
        pv = mat[r][col]
        mat[r] = [x / pv for x in mat[r]]
        for i in range(m):
            if i != r and mat[i][col] != 0:
                factor = mat[i][col]
                mat[i] = [a - factor * b for a, b in zip(mat[i], mat[r])]
        pivot_cols.append(col)
        r += 1
        if r == m:
            break
    for row in mat:
        if all(x == 0 for x in row[:n]) and row[n] != 0:
            return None
    return mat, pivot_cols


def _enumerate_vertices(rows, dim):
    """枚举 H·t ≤ h 多面体的顶点（精确）。

    顶点由 ``dim`` 个线性无关约束的交点给出，再用全部约束校验。
    """
    if dim == 0:
        if all(Fraction(0) <= row[dim] for row in rows):
            return [()]
        return []
    vertices = []
    seen = set()
    for combo in combinations(range(len(rows)), dim):
        matrix = [[rows[i][j] for j in range(dim)] for i in combo]
        rhs = [rows[i][dim] for i in combo]
        point = _solve_square(matrix, rhs)
        if point is None:
            continue
        if all(sum(rows[i][j] * point[j] for j in range(dim)) <= rows[i][dim]
               for i in range(len(rows))):
            key = tuple(point)
            if key not in seen:
                seen.add(key)
                vertices.append(point)
    return vertices


class Analysis:
    """一组约束的求解结果。"""

    def __init__(self, doc, vertices, strict_ok, param=None, variables=None):
        self.doc = doc
        self.vertices = vertices            # 全误差变量赋值 list[dict]
        self.strict_ok = strict_ok          # 存在厚度严格为正的几何
        self._param = param                  # 每变量 -> (const, [t 系数])
        self._variables = variables

    @property
    def feasible(self):
        return bool(self.vertices) and self.strict_ok

    def minmax(self, expr):
        values = [expr_value(expr, assign) for assign in self.vertices]
        return min(values), max(values)

    def max_expr(self, expr):
        return self.minmax(expr)[1]

    def min_expr(self, expr):
        return self.minmax(expr)[0]

    def unique_value(self, expr):
        low, high = self.minmax(expr)
        return low if low == high else None


def analyze_doc(doc):
    """从规范化组文档求所有仍可能成立的整组几何。

    可行域 = 误差区间 + 差值等式 + 层界连续等式 + 厚度 ≥ 0（闭包，用于
    保守极值）；另用一个带松弛变量 z 的顶点枚举判断是否存在厚度严格 > 0
    的点。
    """
    variables = list(doc['variables'])
    index = {name: i for i, name in enumerate(variables)}
    n = len(variables)

    equalities = []
    for constraint in doc.get('constraints', []):
        row = [Fraction(0)] * (n + 1)
        row[index[constraint['a']]] += 1
        row[index[constraint['b']]] -= 1
        row[n] = number(constraint['delta'])
        equalities.append(row)

    thickness_exprs = []
    endpoint_exprs = []
    for face_block in doc['bounds']:
        layer_exprs = []
        for layer in face_block['layers']:
            bottom = expr_from_json(layer['bottom'])
            top = expr_from_json(layer['top'])
            layer_exprs.append((bottom, top))
            endpoint_exprs.extend((bottom, top))
            thickness_exprs.append(sub_expr(top, bottom))
        for (_, top_i), (bottom_next, _) in zip(layer_exprs, layer_exprs[1:]):
            # 相邻层界连续：top_i == bottom_{i+1}
            diff = sub_expr(top_i, bottom_next)
            row = [Fraction(0)] * (n + 1)
            for name, coef in diff['coef'].items():
                row[index[name]] += coef
            row[n] = -diff['c']
            equalities.append(row)

    # 没有等式约束时 _rref 自然返回空矩阵、所有变量都是自由参数，
    # 不能用单位矩阵兜底（那会把无约束变量误固定为 0）。
    rref = _rref(equalities, n)
    if rref is None:
        return Analysis(doc, [], False)
    matrix, pivot_cols = rref
    pivot_set = set(pivot_cols)
    free_cols = [c for c in range(n) if c not in pivot_set]
    free_index = {col: j for j, col in enumerate(free_cols)}
    k = len(free_cols)

    # 每个原变量写成 e_c = const + Σ a_j * t_j
    param = []
    pivot_row_of = {col: r for r, col in enumerate(pivot_cols)}
    for c in range(n):
        if c in free_index:
            coef_t = [Fraction(0)] * k
            coef_t[free_index[c]] = Fraction(1)
            param.append((Fraction(0), coef_t))
        else:
            row = matrix[pivot_row_of[c]]
            const = row[n]
            coef_t = [Fraction(0)] * k
            for fc, j in free_index.items():
                coef_t[j] = -row[fc]
            param.append((const, coef_t))

    def expr_to_t(expr):
        const = expr['c']
        coef_t = [Fraction(0)] * k
        for name, coef in expr['coef'].items():
            ci, acoef = param[index[name]]
            const += coef * ci
            for j in range(k):
                coef_t[j] += coef * acoef[j]
        return const, coef_t

    # 区间约束翻译成 t 空间不等式 Σ a t ≤ β
    rows = []
    for name in variables:
        lo, hi = doc['domains'][name]
        lo, hi = number(lo), number(hi)
        const, coef_t = param[index[name]]
        rows.append(coef_t + [hi - const])            # e ≤ hi
        rows.append([-a for a in coef_t] + [const - lo])  # e ≥ lo

    # 厚度非负（闭包）
    thickness_t = []
    for thickness in thickness_exprs:
        const, coef_t = expr_to_t(thickness)
        thickness_t.append((const, coef_t))
        rows.append([-a for a in coef_t] + [const])   # th ≥ 0

    t_vertices = _enumerate_vertices(rows, k)
    if not t_vertices:
        return Analysis(doc, [], False, param, variables)

    assignments = []
    for point in t_vertices:
        assign = {}
        for c, name in enumerate(variables):
            const, coef_t = param[c]
            value = const + sum(coef_t[j] * point[j] for j in range(k))
            assign[name] = value
        assignments.append(assign)

    # 严格厚度可行：最大化 z，约束 th_j(t) ≥ z 且 z ≥ 0
    # t 空间行布局为 [t 系数(k), rhs]，扩成 (t, z) 行布局 [t 系数(k), z 系数, rhs]
    zrows = [row[:k] + [Fraction(0)] + row[k:] for row in rows]
    zrows.append([Fraction(0)] * k + [Fraction(-1), Fraction(0)])  # -z ≤ 0
    for const, coef_t in thickness_t:
        # th = const + d·t ≥ z  ->  -d·t + z ≤ const
        zrows.append([-a for a in coef_t] + [Fraction(1), const])
    z_vertices = _enumerate_vertices(zrows, k + 1)
    strict_ok = any(point[k] > 0 for point in z_vertices)

    return Analysis(doc, assignments, strict_ok, param, variables)


# ---------------------------------------------------------------------------
# 组实体访问
# ---------------------------------------------------------------------------


def all_groups(tx):
    return list(tx.all('survey_group').values())


def open_groups(tx):
    return [g for g in all_groups(tx) if g.get('status') == 'open']


def group_layer_ids(group):
    return [layer['layer'] for block in group['bounds'] for layer in block['layers']]


def open_group_for_layer(tx, layer_id):
    for group in open_groups(tx):
        if layer_id in group_layer_ids(group):
            return group
    return None


def find_open_group_for_layers(tx, layer_ids):
    wanted = set(layer_ids)
    for group in open_groups(tx):
        if wanted & set(group_layer_ids(group)):
            return group['id']
    return None


def open_groups_for_face(tx, face_id):
    return [g for g in open_groups(tx)
            if any(block['face'] == face_id for block in g['bounds'])]


def unit_has_open_group(tx, unit_id):
    face_ids = {fid for fid, face in tx.all('face').items() if face['unit'] == unit_id}
    return any(any(block['face'] in face_ids for block in g['bounds']) for g in open_groups(tx))


def analyze_group(tx, group):
    return analyze_doc(group)


def group_layer_exprs(group, layer_id):
    """返回组文档中某层的 (bottom_expr, top_expr) 运行时表达式。"""
    for block in group['bounds']:
        for layer in block['layers']:
            if layer['layer'] == layer_id:
                return expr_from_json(layer['bottom']), expr_from_json(layer['top'])
    return None


def group_face_volume_expr(group, face_id, area):
    """该分面在组内所有层的体积表达式（m³）：厚度 mm × 面积 m² / 1000。"""
    total = const_expr(0)
    area_factor = q(area) / 1000
    for block in group['bounds']:
        if block['face'] != face_id:
            continue
        for layer in block['layers']:
            thickness = sub_expr(expr_from_json(layer['top']), expr_from_json(layer['bottom']))
            scaled = {'c': thickness['c'] * area_factor,
                      'coef': {k: v * area_factor for k, v in thickness['coef'].items()}}
            total = add_expr(total, scaled)
    return total


def group_unit_volume_expr(group, face_areas):
    """同一组、同一份赋值下，组内属于本单元的全部受影响层体积之和。"""
    total = const_expr(0)
    for block in group['bounds']:
        area = face_areas.get(block['face'])
        if area is None:
            continue
        total = add_expr(total, group_face_volume_expr(group, block['face'], area))
    return total


# ---------------------------------------------------------------------------
# 容量保证：在同一份可能几何上合计，再取最不利余容
# ---------------------------------------------------------------------------


def _constant_usage(tx, face_id, exclude):
    face = tx.get('face', face_id)
    loose = sum(q(batch['loose']) for batch in tx.all('batch').values() if batch['face'] == face_id)
    cover = sum(q(c['volume']) for c in tx.all('cover').values() if c['face'] == face_id)
    promises = sum(q(job['remaining']) for key, job in tx.all('job').items()
                   if key != exclude and job['face'] == face_id and job['state'] == 'active')
    covered = set()
    for group in open_groups(tx):
        covered.update(group_layer_ids(group))
    fixed_solid = sum((q(layer['top']) - q(layer['bottom'])) * q(face['area']) / 1000
                      for lid, layer in tx.all('layer').items()
                      if layer['face'] == face_id and lid not in covered)
    return loose + cover + promises + fixed_solid


def guarantee_details(tx, face_id, exclude=None):
    """返回目标分面在所有仍可能几何下的最不利容量核对。

    分面门槛取该面自身层体积的最大值；单元门槛在**同一份组内赋值**上合计
    耦合的厚度误差（x、y 抵消不会被拆成各面最大之和），再取最大值。
    """
    face = tx.get('face', face_id)
    unit_id = face['unit']
    faces = {fid: f for fid, f in tx.all('face').items() if f['unit'] == unit_id}
    groups = [g for g in open_groups(tx)
              if any(block['face'] in faces for block in g['bounds'])]
    analyses = [(g, analyze_doc(g)) for g in groups]

    constants = {fid: _constant_usage(tx, fid, exclude) for fid in faces}

    face_worst = {}
    for fid in faces:
        worst = constants[fid]
        for group, analysis in analyses:
            if any(block['face'] == fid for block in group['bounds']):
                expr = group_face_volume_expr(group, fid, faces[fid]['area'])
                worst += analysis.max_expr(expr)
        face_worst[fid] = worst

    unit_worst = sum(constants.values())
    group_terms = []
    for group, analysis in analyses:
        face_areas = {fid: f['area'] for fid, f in faces.items()}
        expr = group_unit_volume_expr(group, face_areas)
        worst = analysis.max_expr(expr)
        unit_worst += worst
        group_terms.append({'group': group['id'], 'worst_group_volume_m3': str(worst)})

    face_remaining = q(face['capacity']) - face_worst[face_id]
    unit_remaining = q(tx.get('unit', unit_id)['capacity']) - unit_worst
    return {
        'remaining': min(face_remaining, unit_remaining),
        'face_remaining': face_remaining,
        'unit_remaining': unit_remaining,
        'face_worst_usage': face_worst[face_id],
        'unit_worst_usage': unit_worst,
        'face_capacity': q(face['capacity']),
        'unit_capacity': q(tx.get('unit', unit_id)['capacity']),
        'groups': [g['id'] for g in groups],
        'group_terms': group_terms,
    }


def guaranteed_remaining(tx, face_id, exclude=None):
    return guarantee_details(tx, face_id, exclude)['remaining']


# ---------------------------------------------------------------------------
# 请求规范化与台账办理
# ---------------------------------------------------------------------------


def _normalize_request(d):
    gid = identity(d.get('id') or d.get('group_id') or d.get('group'))
    errors = d.get('errors')
    require(isinstance(errors, dict) and errors, 'survey_group_errors_required')
    variables = [identity(name) for name in errors]
    domains = {name: parse_interval(errors[name]) for name in variables}

    raw_bounds = d.get('bounds')
    require(isinstance(raw_bounds, list) and raw_bounds, 'survey_group_bounds_required')
    # 兼容与 cell.survey 同形的扁平逐层界：顶层 face + [{layer,bottom,top}]。
    if raw_bounds and isinstance(raw_bounds[0], dict) and 'layer' in raw_bounds[0] \
            and 'layers' not in raw_bounds[0]:
        require(d.get('face'), 'survey_group_face_required')
        raw_bounds = [{'face': identity(d['face']), 'layers': raw_bounds}]
    bounds = []
    referenced = set()
    for block in raw_bounds:
        fid = identity(block['face'])
        raw_layers = block.get('layers')
        require(isinstance(raw_layers, list) and raw_layers, 'survey_group_layers_required')
        layers = []
        for layer in raw_layers:
            lid = identity(layer['layer'])
            bottom = parse_expr(layer['bottom'])
            top = parse_expr(layer['top'])
            referenced.update(bottom['coef'])
            referenced.update(top['coef'])
            layers.append({'layer': lid, 'bottom': expr_json(bottom), 'top': expr_json(top)})
        bounds.append({'face': fid, 'layers': layers})
    unknown = sorted(referenced - set(variables))
    require(not unknown, 'survey_group_unknown_error', unknown=unknown)

    constraints = []
    for raw in d.get('constraints', []):
        a = identity(raw.get('a', raw.get('left')))
        b = identity(raw.get('b', raw.get('right')))
        delta = number(raw.get('delta', 0))
        require(a in domains and b in domains, 'survey_group_unknown_error',
                unknown=[name for name in (a, b) if name not in domains])
        constraints.append({'a': a, 'b': b, 'delta': str(delta)})

    return {
        'id': gid,
        'request': d['request'],
        'at': d['at'],
        'variables': variables,
        'domains': {name: [str(lo), str(hi)] for name, (lo, hi) in domains.items()},
        'constraints': constraints,
        'bounds': bounds,
        'supplements': [],
        'status': 'open',
        'resolved': None,
    }


def _ledger_checks(tx, doc):
    layer_ids = []
    for block in doc['bounds']:
        face = tx.get('face', block['face'])
        prior = sorted(((lid, row) for lid, row in tx.all('layer').items()
                       if row['face'] == block['face']), key=lambda item: item[1]['order'])
        prior_ids = [lid for lid, _ in prior]
        declared = [layer['layer'] for layer in block['layers']]
        require(declared == prior_ids, 'survey_group_scope',
                face=block['face'], declared=declared, current=prior_ids)
        require(not face.get('physical_at') or tx.at >= face['physical_at'],
                'physical_time_regression', face=block['face'])
        layer_ids.extend(declared)
    busy = find_open_group_for_layers(tx, layer_ids)
    require(busy is None, 'survey_group_pending', group=busy)
    return layer_ids


def _endpoint_values(analysis, doc):
    values = {}
    all_unique = True
    for block in doc['bounds']:
        for layer in block['layers']:
            bottom = analysis.unique_value(expr_from_json(layer['bottom']))
            top = analysis.unique_value(expr_from_json(layer['top']))
            if bottom is None or top is None:
                all_unique = False
            values[layer['layer']] = (bottom, top)
    return values, all_unique


def _evaluation_summary(analysis, doc):
    endpoints = {}
    for block in doc['bounds']:
        for layer in block['layers']:
            for endpoint, expr in (('bottom', expr_from_json(layer['bottom'])),
                                   ('top', expr_from_json(layer['top']))):
                low, high = analysis.minmax(expr)
                endpoints[f"{layer['layer']}:{endpoint}"] = {
                    'min_mm': str(low), 'max_mm': str(high),
                    'unique': low == high, 'value_mm': str(low) if low == high else None}
    return {'feasible_vertices': len(analysis.vertices), 'endpoints': endpoints}


def _gas_refresh(tx, layer_ids):
    from .gas import group_geometry_refresh
    return group_geometry_refresh(tx, layer_ids)


def _refresh_units(tx, doc):
    from .coupling import refresh_faces
    units = {tx.get('face', block['face'])['unit'] for block in doc['bounds']}
    for unit_id in units:
        refresh_faces(tx, unit=unit_id)
    return sorted(units)


def _resolve(tx, doc, values, supplement):
    from . import cell
    from .gas import geometry_changed
    gid = doc['id']
    resolve_key = f'group-resolve:{gid}'
    resolved_bounds = {}
    changed = []
    exceeded_faces = []
    for block in doc['bounds']:
        fid = block['face']
        face = tx.get('face', fid)
        bounds_rows = []
        for layer in block['layers']:
            lid = layer['layer']
            bottom, top = values[lid]
            require(bottom is not None and top is not None and bottom < top,
                    'survey_group_infeasible', group=gid)
            row = tx.get('layer', lid)
            tx.put('layer', lid, {**row, 'bottom': bottom, 'top': top,
                                  'geometry': int(q(row['geometry'])) + 1,
                                  'survey': resolve_key})
            changed.append(lid)
            bounds_rows.append([lid, str(bottom), str(top)])
            resolved_bounds[lid] = {'bottom': str(bottom), 'top': str(top)}
        tx.put('survey_geometry', f'{resolve_key}:{fid}',
               {'bounds': bounds_rows, 'face': fid, 'seq': tx.seq, 'group': gid,
                'via': (supplement or {}).get('request', doc['request'])}, new=True)
        unit = tx.get('unit', face['unit'])
        unit_total = sum(cell.usage(tx, i, False)
                         for i, f in tx.all('face').items() if f['unit'] == face['unit'])
        exceeded = (cell.usage(tx, fid, False) > q(face['capacity'])
                    or unit_total > q(unit['capacity']))
        if exceeded:
            exceeded_faces.append(fid)
        tx.put('face', fid, {**face, 'survey_group': None,
                             'survey_issue': f'{resolve_key}:{fid}' if exceeded else None,
                             'physical_at': max(tx.at, face.get('physical_at', ''))})
    units = sorted({tx.get('face', block['face'])['unit'] for block in doc['bounds']})
    doc['status'] = 'resolved'
    doc['resolved'] = {'seq': tx.seq, 'at': tx.at,
                       'via': (supplement or {}).get('request', doc['request']),
                       'bounds': resolved_bounds, 'exceeded_faces': exceeded_faces}
    if supplement:
        doc['supplements'].append(supplement)
    doc['evaluation'] = {'resolved': True, 'units': units}
    tx.put('survey_group', gid, doc)
    # 组已落界关闭后，交回既有几何复核：合格则恢复可抽，越界则置修井并关闭额度。
    gas_results = geometry_changed(tx, changed)
    from .coupling import refresh_faces
    for unit_id in units:
        refresh_faces(tx, unit=unit_id)
    reasons = ['survey_over_capacity'] if exceeded_faces else []
    return {'state': 'resolved', 'object': gid, 'reasons': reasons,
            'resolved': resolved_bounds, 'exceeded_faces': exceeded_faces,
            'gas': gas_results, 'units': units}


def _open_persist(tx, doc, analysis, layer_ids, supplement, new):
    doc['status'] = 'open'
    doc['evaluation'] = _evaluation_summary(analysis, doc)
    if supplement:
        doc['supplements'].append(supplement)
    tx.put('survey_group', doc['id'], doc, new=new)
    for block in doc['bounds']:
        face = tx.get('face', block['face'])
        tx.put('face', block['face'], {**face, 'survey_group': doc['id']})
    gas_results = _gas_refresh(tx, layer_ids)
    units = _refresh_units(tx, doc)
    return {'state': 'pending', 'object': doc['id'], 'reasons': ['geometry_pending'],
            'group': {'id': doc['id'], 'status': 'open',
                      'variables': doc['variables'], 'domains': doc['domains'],
                      'constraints': doc['constraints'],
                      'evaluation': doc['evaluation']},
            'gas': gas_results, 'units': units}


def submit(tx, d):
    doc = _normalize_request(d)
    require(tx.get('survey_group', doc['id'], optional=True) is None,
            'survey_group_exists', group=doc['id'])
    layer_ids = _ledger_checks(tx, doc)
    analysis = analyze_doc(doc)
    require(analysis.feasible, 'survey_group_infeasible', group=doc['id'],
            reason='no_geometry_satisfies_constraints')
    values, all_unique = _endpoint_values(analysis, doc)
    if all_unique:
        return _resolve(tx, doc, values, None)
    return _open_persist(tx, doc, analysis, layer_ids, None, new=True)


def supplement(tx, d):
    gid = identity(d.get('group') or d.get('group_id') or d.get('id'))
    doc = tx.get('survey_group', gid)
    require(doc['status'] == 'open', 'survey_group_closed', group=gid, status=doc['status'])

    current = {name: (number(lo), number(hi)) for name, (lo, hi) in doc['domains'].items()}
    domains = dict(current)
    readings = d.get('readings') or {}
    intervals = d.get('intervals') or {}
    raw_constraints = d.get('constraints') or []
    require(readings or intervals or raw_constraints, 'survey_group_empty_supplement')

    for name, raw in readings.items():
        require(name in domains, 'survey_group_unknown_error', name=name)
        value = number(raw)
        lo, hi = domains[name]
        require(lo <= value <= hi, 'survey_group_not_narrowing', name=name,
                value=str(value), interval=[str(lo), str(hi)])
        domains[name] = (value, value)

    interval_records = {}
    for name, raw in intervals.items():
        lo, hi = parse_interval(raw)
        require(name in domains, 'survey_group_unknown_error', name=name)
        cur_lo, cur_hi = domains[name]
        require(lo >= cur_lo and hi <= cur_hi, 'survey_group_not_narrowing', name=name,
                interval=[str(lo), str(hi)], current=[str(cur_lo), str(cur_hi)])
        domains[name] = (lo, hi)
        interval_records[name] = [str(lo), str(hi)]

    added = []
    for raw in raw_constraints:
        a = identity(raw.get('a', raw.get('left')))
        b = identity(raw.get('b', raw.get('right')))
        delta = number(raw.get('delta', 0))
        require(a in domains and b in domains, 'survey_group_unknown_error',
                unknown=[name for name in (a, b) if name not in domains])
        added.append({'a': a, 'b': b, 'delta': str(delta)})

    merged = dict(doc)
    merged['domains'] = {name: [str(lo), str(hi)] for name, (lo, hi) in domains.items()}
    merged['constraints'] = list(doc.get('constraints', [])) + added

    analysis = analyze_doc(merged)
    require(analysis.feasible, 'survey_group_infeasible', group=gid,
            reason='supplement_contradicts_current_group')
    values, all_unique = _endpoint_values(analysis, merged)
    supplement_record = {
        'request': d['request'], 'seq': tx.seq, 'at': tx.at,
        'readings': {name: str(number(value)) for name, value in readings.items()},
        'intervals': interval_records,
        'constraints': added,
    }
    layer_ids = group_layer_ids(merged)
    if all_unique:
        return _resolve(tx, merged, values, supplement_record)
    return _open_persist(tx, merged, analysis, layer_ids, supplement_record, new=False)
