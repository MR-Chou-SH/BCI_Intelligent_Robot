"""English coarse, subgoal, and true-atomic labels indexed by action rows.

CLI exports labels for an existing qualified trajectory to a fresh JSON file;
original trajectories, reports and dataset indexes are never modified.
- ``fine_segments`` retains the subgoal chain (``L1/L2/HEAT/B1``) for backward compatibility.
- ``atomic_segments`` splits composite ``HEAT`` into its exact recorded ``R3/R1/R4/R2``
  primitive skill rows and carries hierarchical bridge + Markov remaining-plan prompts.
"""
import argparse
import hashlib
import json
from pathlib import Path
import numpy as np
from integration.kitchen.tasks.catalog import ATOMIC, HEAT, chain
from integration.kitchen.tasks.language import (
    SCHEMA,
    coarse_instruction,
    coarse_instruction_variants,
    hierarchical_bridge_instruction,
    instruction,
    instruction_variants,
    remaining_instruction,
    remaining_instruction_variants,
    sequenced_coarse_instruction,
)
from integration.kitchen.validation.success import validate_timeline
from .replay import read_compact


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def build_annotations(path):
    data = read_compact(path)
    if data['schema'] != 'kitchen_state_actions_v3':
        raise ValueError('LANGUAGE_REQUIRES_POLICY_ACTIONS_V3')
    case = data.get('task')
    raw = data.get('segments', [])
    if not case:
        raise ValueError('NO_TASK_TIMELINE')
    validate_timeline(case, raw, data['start_tick'], data['end_tick'])
    skills = list(chain(case))
    groups = []
    cursor = 0
    for skill in skills:
        count = len(raw) - (len(skills) - 1) if skill == HEAT else 1
        groups.append(raw[cursor:cursor + count])
        cursor += count
    starts = data.get('language_stages', [])
    if starts:
        if [s['skill'] for s in starts] != skills:
            raise ValueError('LANGUAGE_STAGE_CHAIN_MISMATCH')
        boundaries = [s['start_tick'] for s in starts]
    else:
        # Read-only historical export: combine actual atomic H stages and
        # assign between-skill withdrawal to the preceding semantic stage.
        boundaries = [group[0]['start_tick'] for group in groups]
        boundaries[0] = data['start_tick']
    if (boundaries[0] != data['start_tick'] or any(type(t) is not int for t in boundaries)
            or any(a >= b for a, b in zip(boundaries, boundaries[1:]))):
        raise ValueError('INVALID_LANGUAGE_STAGE_CLOCK')
    boundaries.append(data['end_tick'])
    ticks = data['actions/tick']
    n = len(ticks)
    if not n:
        raise ValueError('NO_POLICY_ACTIONS')
    indices = [int(np.searchsorted(ticks, t, side='left')) for t in boundaries]
    coarse_canon = coarse_instruction(case)
    coarse_seq = sequenced_coarse_instruction(case)

    fine = []
    atomic_raw = []
    for i, (skill, group) in enumerate(zip(skills, groups)):
        a, b = boundaries[i:i + 2]
        first, last = indices[i:i + 2]
        if not (a <= group[0]['start_tick'] < group[-1]['end_tick'] <= b and 0 <= first < last <= n):
            raise ValueError('LANGUAGE_RANGE_DOES_NOT_COVER_SKILLS')
        if a % 20 or b % 20:
            raise ValueError('LANGUAGE_STAGE_NOT_ON_CONTROL_BOUNDARY')
        sub_inst = instruction(skill, case)
        rem_sub = remaining_instruction(skills[i:], case)
        fine.append({
            'skill': skill,
            'instruction': sub_inst,
            'instruction_variants': instruction_variants(skill, case),
            'remaining_instruction': rem_sub,
            'remaining_instruction_variants': remaining_instruction_variants(skills[i:], case),
            'start_step': first,
            'end_step': last,
        })

        # Partition [a, b) into true atomic primitive skills using recorded segment start ticks.
        sub_ticks = [a] + [int(seg['start_tick']) for seg in group[1:]] + [b]
        for j, seg in enumerate(group):
            sa, sb = sub_ticks[j], sub_ticks[j + 1]
            if sa % 20 or sb % 20 or not (sa < sb):
                raise ValueError('INVALID_ATOMIC_SEGMENT_BOUNDARY')
            s_first = int(np.searchsorted(ticks, sa, side='left'))
            s_last = int(np.searchsorted(ticks, sb, side='left'))
            if not (first <= s_first < s_last <= last):
                raise ValueError('ATOMIC_RANGE_DOES_NOT_TILE_STAGE')
            if seg['skill'] not in ATOMIC:
                raise ValueError('NON_ATOMIC_PRIMITIVE_SKILL: ' + str(seg['skill']))
            atomic_raw.append((seg['skill'], skill, s_first, s_last))

    if indices[0] != 0 or indices[-1] != n:
        raise ValueError('LANGUAGE_RANGE_DOES_NOT_COVER_ACTIONS')
    if not atomic_raw or atomic_raw[0][2] != 0 or atomic_raw[-1][3] != n:
        raise ValueError('ATOMIC_RANGE_DOES_NOT_COVER_ACTIONS')
    for (_, _, _, prev_end), (_, _, next_start, _) in zip(atomic_raw[:-1], atomic_raw[1:]):
        if prev_end != next_start:
            raise ValueError('ATOMIC_SEGMENTS_NOT_CONTIGUOUS')

    atomic_chain = [item[0] for item in atomic_raw]
    atomic_segments = []
    for k, (prim_skill, parent_skill, s_first, s_last) in enumerate(atomic_raw):
        prim_inst = instruction(prim_skill, case)
        atomic_segments.append({
            'skill': prim_skill,
            'parent_skill': parent_skill,
            'instruction': prim_inst,
            'instruction_variants': instruction_variants(prim_skill, case),
            'hierarchical_instruction': hierarchical_bridge_instruction(coarse_seq, prim_inst),
            'remaining_instruction': remaining_instruction(atomic_chain[k:], case),
            'remaining_instruction_variants': remaining_instruction_variants(atomic_chain[k:], case),
            'start_step': s_first,
            'end_step': s_last,
        })

    return {
        'schema': SCHEMA,
        'case_id': case['case_id'],
        'language': 'en',
        'targets': {slot: case[key] for slot, key in [('fruit', 'fruit'), ('food', 'meal')] if case.get(key)},
        'coarse_instruction': coarse_canon,
        'sequenced_coarse_instruction': coarse_seq,
        'coarse_instruction_variants': coarse_instruction_variants(case),
        'num_steps': n,
        'step_indexing': 'zero_based_half_open_action_rows',
        'fine_segments': fine,
        'atomic_segments': atomic_segments,
        'trajectory_sha256': digest(path),
    }


def validate_sidecar(trajectory, path, expected_sha256):
    path = Path(path)
    if digest(path) != expected_sha256:
        raise ValueError('Language annotation hash mismatch')
    if json.loads(path.read_text()) != build_annotations(trajectory):
        raise ValueError('Language annotation does not match trajectory')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trajectory', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    report = json.loads(args.trajectory.with_name('report.json').read_text())
    if (report.get('status') != 'QUALIFIED_EXPERT' or report.get('task_success') is not True
            or report.get('verification', {}).get('sha256') != digest(args.trajectory)):
        parser.error('Export requires the matching sealed qualified report')
    annotation = build_annotations(args.trajectory)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(annotation, stream, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({
        'annotation': str(args.output),
        'num_steps': annotation['num_steps'],
        'fine_segments': len(annotation['fine_segments']),
        'atomic_segments': len(annotation['atomic_segments']),
    }))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
