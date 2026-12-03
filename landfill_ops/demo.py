"""可反复过账的离线交班夹具。"""
import json
from pathlib import Path

from .audit import audit


def play(store, steps):
    results = {}
    for step in steps:
        data = {key: results[value['seq_of']]['seq'] if isinstance(value, dict) and set(value) == {'seq_of'} else value
                for key, value in step['data'].items()}
        result = store.execute(step['op'], data)
        expected = step.get('reasons')
        if result['accepted'] != (expected is None) or expected and result['reasons'] != expected or 'state' in step and result['state'] != step['state']:
            raise ValueError(f"夹具裁定不符 {data['request']} {step['op']} {result}")
        results[data['request']] = result
    return results


def run(store):
    steps = json.loads(Path(__file__).with_name('fixtures').joinpath('handover.json').read_text(encoding='utf-8'))
    results = play(store, steps)
    report = audit(store.db)
    return {key: report[key] for key in ('consistent', 'faces', 'liquid_liters', 'gas_windows_sl', 'pending')} | {'steps': len(results)}
