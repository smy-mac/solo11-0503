#!/usr/bin/env python3
"""火炬未燃甲烷额度预约 —— 临时 SQLite 全情节演练与交班核对脚本。

用法：
    python3 -B scripts/verify_gas_quota_workbench.py [工作目录]

不依赖任何外部服务；所有台账都是工作目录下的临时 SQLite。脚本复用
tests/test_gas_quota_bookings.py 里的最小气账工作台，顺序走完：
  1. 成组联合预约（A 09:00/11:00、B 仅 09:30，上限 10 甲烷）；
  2. 繁忙时段下的稳定默认策略（busy_aware -> A 11:00）与 earliest 对照；
  3. 已燃 8 L -> 重开账 -> 4 可签/5 退回 -> 09:00 凭条兑现接替 -> 追加 1 退回
     -> 重复凭条幂等（第一份交班结果）；
  4. 先签 A 09:30/10 甲烷，再补录 09:00 未燃 2 甲烷 -> A 标冲突与窗口、
     新约抢不到额度、撤销重办（第二份交班结果，含补录前截面核对）。
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from landfill_ops import audit, gas  # noqa: E402
from tests.test_gas_quota_bookings import Workbench, at_iso, member, when  # noqa: E402


def line(title=''):
    print('\n' + '=' * 78)
    if title:
        print(title)
    print('=' * 78)


def show(label, value):
    print(f'\n-- {label} --')
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def check(condition, message):
    if not condition:
        raise AssertionError('核对失败：' + message)
    print(f'  [OK] {message}')


def scenario_group(root):
    line('情节 1 · 成组预约原子性：上限 10 标准升甲烷，A=[09:00,11:00]，B=[09:30]')
    w = Workbench(root / 'group.sqlite')
    w.extract('lot-A', 10, 'one', (8, 10))
    w.extract('lot-B', 10, 'one', (8, 11))
    w.quota(limit='10', clock=(8, 20))
    res = w.book('grp-main', [
        member('A', 'lot-A', 10, [(9, 0), (11, 0)]),
        member('B', 'lot-B', 10, [(9, 30)])], clock=(8, 30), request='group-main')
    check(res['accepted'], '整组签发成功')
    for b in res['bookings']:
        print(f"  签下 {b['id']}: {b['chosen']}  甲烷 {b['methane_sl']} L  "
              f"候选序号 {b['candidate_index']}  策略 {b['policy']}")
        print(f"        依据：{b['basis']}")
    chosen = {b['id']: when(b['chosen']) for b in res['bookings']}
    check(chosen['A'] == when(at_iso(11, 0)), 'A 被联合求解安排到 11:00（09:00 与 B 09:30 同窗超载）')
    check(chosen['B'] == when(at_iso(9, 30)), 'B 保持唯一候选 09:30')
    check(w.quota_view()['violations'] == [], '签发后全部半开 60 分钟窗口不超限')
    check(w.audit()['consistent'], '审计分录与实物余额一致')
    w.close()

    w2 = Workbench(root / 'group-bad.sqlite')
    w2.extract('lot-A', 10, 'one', (8, 10))
    w2.extract('lot-B', 10, 'one', (8, 11))
    w2.quota(limit='10')
    bad = w2.book('grp-bad', [member('A0', 'lot-A', 10, [(9, 0)]),
                               member('B0', 'lot-B', 10, [(9, 30)])],
                  clock=(8, 30), request='group-bad')
    check(not bad['accepted'] and bad['reasons'] == ['booking_group_infeasible'],
          'A 只有 09:00 时整组退回：' + ','.join(bad['reasons']))
    check(w2.snapshot().get('gas_booking', {}) == {}, '整组退回后没有任何预约落账')
    w2.close()


def scenario_busy(root):
    line('情节 2 · 繁忙时段 09:15-10:15 仅作决策依据：默认 busy_aware vs earliest')
    date = '2043-01-04'
    busy = [{'id': 'busy-morning', 'start': at_iso(9, 15, date), 'end': at_iso(10, 15, date)}]

    w = Workbench(root / 'busy-default.sqlite', date=date)
    w.extract('lot-A', 10, 'one', (8, 10))
    w.extract('lot-B', 10, 'one', (8, 11))
    w.quota(limit='10', clock=(8, 20), busy=busy)
    res_a = w.book('grp-A', [member('A', 'lot-A', 10, [(9, 0), (11, 0)], date)],
                   clock=(8, 30), request='busy-A')
    check(res_a['accepted'], '默认策略 A 签发')
    print('  可选方案排序（选最小繁忙重叠，再按最早时刻稳定排序）：')
    for opt in res_a['selection_options']:
        print(f"    rank {opt['rank']} selected={opt['selected']} "
              f"busy_overlap={opt['busy_overlap_minutes']}min assignment={opt['assignment']}")
    check(when(res_a['bookings'][0]['chosen']) == when(at_iso(11, 0, date)),
          '稳定默认办法选定 A=11:00，跨过繁忙时段，为早班未报单交接留额度')
    res_b = w.book('grp-B', [member('B', 'lot-B', 10, [(9, 30)], date)],
                   clock=(8, 31), request='busy-B')
    check(res_b['accepted'] and when(res_b['bookings'][0]['chosen']) == when(at_iso(9, 30, date)),
          '随后新请求 B@09:30 在 A=11:00 下可以签下')
    check(when(w.booking('A')['chosen']) == when(at_iso(11, 0, date)), 'A 的公布时刻未被挪动')
    w.close()

    w2 = Workbench(root / 'busy-earliest.sqlite', date=date)
    w2.extract('lot-A', 10, 'one', (8, 10))
    w2.extract('lot-B', 10, 'one', (8, 11))
    w2.quota(limit='10', clock=(8, 20), busy=busy)
    ae = w2.book('grp-Ae', [member('A', 'lot-A', 10, [(9, 0), (11, 0)], date)],
                 clock=(8, 30), request='earliest-A', policy='earliest')
    check(when(ae['bookings'][0]['chosen']) == when(at_iso(9, 0, date)),
          '对照 earliest：A 按最早办结签 09:00')
    be = w2.book('grp-Be', [member('B', 'lot-B', 10, [(9, 30)], date)],
                 clock=(8, 31), request='earliest-B')
    check(not be['accepted'] and be['reasons'] == ['booking_group_infeasible'],
          'earliest 签法下 B@09:30 必须退回')
    check(when(w2.booking('A')['chosen']) == when(at_iso(9, 0, date)), '对照签法中 A 也未被私下挪动')
    w2.close()

    w3 = Workbench(root / 'busy-solo.sqlite', date=date)
    w3.extract('lot-S', 10, 'one', (8, 10))
    w3.quota(limit='10', clock=(8, 20), busy=busy)
    solo = w3.book('grp-S', [member('S', 'lot-S', 10, [(9, 30)], date)],
                   clock=(8, 25), request='busy-solo')
    check(solo['accepted'] and when(solo['bookings'][0]['chosen']) == when(at_iso(9, 30, date)),
          '唯一候选落在繁忙时段内且额度充足时仍可签（繁忙非硬约束）')
    w3.close()


def scenario_fulfillment(root):
    line('交班账之一 · 20L(甲烷1/2) 足额预约 09:00 -> 稳定段燃 8L -> 重开 -> 兑现 -> 幂等')
    date = '2043-01-05'
    w = Workbench(root / 'handover-1-fulfill.sqlite', date=date)
    w.extract('lot-g1', 20, 'half', (8, 10))
    w.extract('lot-g2a', 10, 'one', (8, 11))
    w.extract('lot-g2b', 10, 'one', (8, 12))
    w.extract('lot-g3', 10, 'one', (8, 13))
    w.quota(limit='10', clock=(8, 20))
    signed = w.book('grp-g1', [member('bk-g1', 'lot-g1', 20, [(9, 0)], date)],
                    clock=(8, 25), request='g1-full')
    check(signed['accepted'] and signed['bookings'][0]['methane_sl'] == '10',
          '20 L、比例 1/2 的气签下 09:00 足额预约，占 10 甲烷')
    w.flare('ignite', (8, 30), 'ig-g1')
    w.flare('stable', (8, 31), 'st-g1')
    burned = w.flare('burn', (8, 32), 'burn-g1-8', share='lot-g1', interval='st-g1', sl=8)
    check(burned['accepted'], '有效稳定段经原入口确认已燃 8 标准升')
    check(w.snapshot()['gas_share']['lot-g1']['remaining'] == '12', '实物余额剩 12 L')
    pending_burn = w.flare('burn', (8, 33), 'burn-g1-pending', share='lot-g1',
                           interval='missing-stable-interval', sl=4)
    check(pending_burn['state'] == 'pending'
          and w.snapshot()['gas_share']['lot-g1']['remaining'] == '12',
          '稳定段以外的燃烧声明挂待核差异，不扣份额、不腾额度')

    w.reopen()
    check(when(w.booking('bk-g1')['chosen']) == when(at_iso(9, 0, date)),
          '关闭并重开 SQLite 后原预约时刻仍是 09:00')
    g1 = next(b for b in w.quota_view()['bookings'] if b['id'] == 'bk-g1')
    check(g1['effective_pending_gas_sl'] == '12' and g1['pending_methane_sl'] == '6',
          '在约待兑现收缩为 12 L 气 = 6 甲烷（燃烧不占额度但缩小可兑现量）')
    show('重开后 bk-g1 的额度视图', g1)

    try5 = w.book('grp-try5', [member('bk-try5', 'lot-g2a', 5, [(9, 30)], date)],
                  clock=(8, 40), request='try5')
    check(not try5['accepted'] and try5['reasons'] == ['booking_group_infeasible'],
          '另一份气在 09:30 签 5 甲烷：6+5=11 超限，退回')
    sign4 = w.book('grp-g2', [member('bk-g2', 'lot-g2b', 4, [(9, 30)], date)],
                    clock=(8, 41), request='sign4')
    check(sign4['accepted'], '签 4 甲烷：6+4=10 恰等上限，签下')

    fulfill = w.flare('unburned', (9, 0), 'rcpt-g1-12', share='lot-g1', sl=12, booking='bk-g1')
    check(fulfill['accepted'], '09:00 引用原预约提交剩余 12 L 未燃回执')
    state = w.snapshot()
    check(state['gas_booking']['bk-g1']['status'] == 'closed_short'
          and state['gas_booking']['bk-g1']['fulfilled_sl'] == '12'
          and state['gas_booking']['bk-g1']['short_sl'] == '8',
          '原预约结清（12 兑现 + 8 此前已燃），时刻未变')
    view = w.quota_view()
    refs = {e['ref']: e['methane_sl'] for e in view['occupancy']}
    check(refs.get('receipt:rcpt-g1-12') == '6' and 'booking:bk-g1' not in refs,
          '实际未燃 6 甲烷接替原 6 升预约占量')
    check(refs.get('booking:bk-g2') == '4', '09:30 的 4 升预约仍在占额')

    add1 = w.book('grp-add1', [member('bk-g3', 'lot-g3', 1, [(9, 0)], date)],
                  clock=(9, 0), request='add1')
    check(not add1['accepted'] and add1['reasons'] == ['booking_group_infeasible'],
          '同窗追加 1 升：6+4+1=11，仍退回')

    duplicate = w.s.execute('gas.flare-receipt', {
        'request': 'duplicate-rcpt-g1', 'at': at_iso(9, 0, date), 'flare': 'F', 'window': 'QW',
        'kind': 'unburned', 'share': 'lot-g1', 'sl': 12, 'booking': 'bk-g1',
        'receipt': 'rcpt-g1-12'})
    check(duplicate == fulfill, '重复交同一实物凭条返回原裁定（幂等）')
    actual_g1 = [a for a in w.quota_view()['actual_unburned'] if a['share'] == 'lot-g1']
    from fractions import Fraction
    check(len(actual_g1) == 1 and sum((Fraction(a['methane_sl']) for a in actual_g1), Fraction(0)) == 6,
          '重复凭条未再扣份额或额度（lot-g1 实际未燃仍为 6 甲烷、1 条回执）')
    report = w.audit()
    check(report['consistent'], '审计一致')
    check(report['gas_windows_sl']['F:QW'] ==
          {'extracted': '50', 'burned': '8', 'unburned': '12', 'pending': '30'},
          '火炬窗口实物账核对：' + json.dumps(report['gas_windows_sl']['F:QW'], ensure_ascii=False))
    show('交班账之一 · 最终额度截面 quota_report', w.quota_view())
    w.close()
    return root / 'handover-1-fulfill.sqlite'


def scenario_late_conflict(root):
    line('交班账之二 · 先签 A@09:30/10 甲烷，再补录 09:00 未燃 2 甲烷 -> 冲突留痕')
    date = '2043-01-06'
    path = root / 'handover-2-conflict.sqlite'
    w = Workbench(path, date=date)
    w.extract('lot-A', 10, 'one', (8, 10))
    w.extract('lot-B', 10, 'one', (8, 11))
    w.extract('lot-C', 10, 'one', (8, 12))
    w.quota(limit='10', clock=(8, 20))
    signed_a = w.book('grp-A', [member('A', 'lot-A', 10, [(9, 30)], date)],
                      clock=(8, 25), request='shift-A-booking')
    check(signed_a['accepted'], 'A 先签下 09:30 的 10 升甲烷预约')
    seq_a = signed_a['seq']

    before = gas.quota_report(w.s.db, seq=seq_a)['F']
    a_before = next(b for b in before['bookings'] if b['id'] == 'A')
    check(a_before['status'] == 'active' and before['violations'] == [],
          f'补录前提交截面 seq={seq_a} 可查 A 确已签发且可兑现（audit.show --seq 同样可查）')
    show(f'补录前截面（seq={seq_a}）A 的记录', audit.show(w.s.db, 'gas', seq=seq_a, key='A')['objects']['gas_booking'])

    late = w.flare('unburned', (9, 0), 'rcpt-late-B-2', share='lot-B', sl=2)
    check(late['accepted'], '另一份气 09:00 已未燃交接 2 甲烷的具名回执经原入口入账')
    a = w.booking('A')
    check(a['status'] == 'conflict', '已公布的 A 被标明 conflict，不再显示为可兑现')
    win = a['conflict_windows'][0]
    check(when(win['start']) == when(at_iso(9, 0, date)) and when(win['end']) == when(at_iso(10, 0, date))
          and win['load_methane'] == '12',
          'A 所涉窗口 [09:00,10:00) 负载 12 > 上限 10：' + json.dumps(win, ensure_ascii=False))
    show('交班账之二 · 冲突 A 与所涉窗口', a)

    steal = w.book('grp-C-steal', [member('C', 'lot-C', 10, [(9, 15)], date)],
                   clock=(9, 5), request='steal-C')
    check(not steal['accepted'] and steal['reasons'] == ['booking_group_infeasible'],
          '冲突期间新预约不能抢走 A 原留额度（09:15 签 10 退回）')

    w.cancel('A', clock=(9, 10), request='cancel-A')
    check(w.booking('A')['status'] == 'cancelled', '冲突 A 保留给值班员撤销（不当作已排放）')
    rebook = w.book('grp-A2', [member('A2', 'lot-A', 10, [(11, 0)], date)],
                    clock=(9, 15), request='rebook-A2')
    check(rebook['accepted'] and when(rebook['bookings'][0]['chosen']) == when(at_iso(11, 0, date)),
          '撤销后用原气份重新办理 A2@11:00 成功')
    book9 = w.book('grp-C9', [member('C9', 'lot-C', 9, [(9, 30)], date)],
                   clock=(9, 18), request='book-C9')
    check(not book9['accepted'], '早窗实际 2 升之外签 9 仍退回')
    book8 = w.book('grp-C8', [member('C8', 'lot-C', 8, [(9, 30)], date)],
                   clock=(9, 19), request='book-C8')
    check(book8['accepted'], '签 8（2+8=10）成功，处置闭环')
    report = w.audit()
    check(report['consistent'], '第二份账审计一致')
    show('交班账之二 · 最终额度截面 quota_report', w.quota_view())
    w.close()
    return path


def main(argv):
    root = Path(argv[1]) if len(argv) > 1 else Path(tempfile.mkdtemp(prefix='gas-quota-workbench-'))
    root.mkdir(parents=True, exist_ok=True)
    print(f'临时 SQLite 工作目录：{root}')
    scenario_group(root)
    scenario_busy(root)
    p1 = scenario_fulfillment(root)
    p2 = scenario_late_conflict(root)
    line('全部情节核对通过')
    print(f'两份交班台账：\n  {p1}\n  {p2}')
    print('复核命令示例：')
    print(f'  python3 -B -m landfill_ops --db {p1} gas show --id bk-g1')
    print(f'  python3 -B -m landfill_ops --db {p2} audit')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except AssertionError as exc:
        print('\n' + str(exc), file=sys.stderr)
        sys.exit(1)
