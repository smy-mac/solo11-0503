"""从排水、液位及实体几何计算交班限制。"""
from .store import q


def head(well):
    return q(well['zero_mm']) + q(well['liters']) * q(well['mm_per_l'])


def liquid_blocks(well, recovery=False):
    reasons = []
    if not well['drain_ok']:
        reasons.append('drain_unavailable')
    if well.get('pending'):
        reasons.append('liquid_pending')
    sample = well.get('sample')
    calculated = head(well)
    if not sample or sample['generation'] != well['generation'] or sample['balance_seq'] != well['balance_seq']:
        reasons.append('head_evidence_stale')
    elif abs(q(sample['mm']) - calculated) > q(well['tolerance_mm']):
        reasons.append('head_mismatch')
    limit = q(well['recover_mm'] if recovery or well['locked'] else well['limit_mm'])
    if calculated > limit or sample and sample['generation'] == well['generation'] and sample['balance_seq'] == well['balance_seq'] and q(sample['mm']) > limit:
        reasons.append('head_high')
    return reasons


def well_changed(tx, key, well, recompute=True):
    if head(well) > q(well['limit_mm']):
        well['locked'] = True
    sample = well.get('sample')
    if sample and sample['balance_seq'] == well['balance_seq'] and sample['generation'] == well['generation'] and q(sample['mm']) > q(well['limit_mm']):
        well['locked'] = True
    if well['locked'] and not liquid_blocks(well, recovery=True):
        well['locked'] = False
    tx.put('well', key, well)
    if recompute:
        refresh_faces(tx, well=key)


def refresh_faces(tx, well=None, unit=None):
    from .cell import decision
    for key, face in tx.all('face').items():
        if (well is None or face['well'] == well) and (unit is None or face['unit'] == unit):
            status, reasons, evidence = decision(tx, key, face)
            if (status, reasons, evidence) != (face.get('state'), face.get('reasons'), face.get('basis')):
                tx.put('face', key, {**face, 'state': status, 'reasons': reasons, 'basis': evidence})
