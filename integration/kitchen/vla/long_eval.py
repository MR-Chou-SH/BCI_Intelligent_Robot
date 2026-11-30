"""Fresh-seed batch evaluation of long composite tasks, with review videos.

Long D-series tasks cannot be judged on their recorded initial states: those
episodes*are* the training data, so a rollout from them measures memorisation.
Their ``prepare()`` is only the one-second initial settle, so a fresh research
seed rebuilds an unseen initial scene by ``reset(seed)`` + 500 substeps -- the
procedure already used for L1. Tasks whose preparation loads the tray or the
oven (R1-R4, D03, loaded B1) keep the recorded states and are rejected here.

Every episode is a separate rollout subprocess writing its own sealed
``report.json``; this driver only schedules, verifies identity and summarises.
Reuses ``evaluate.trial`` so success/exit-code and checkpoint-identity rules are
identical to the L1 batch.
"""
import argparse
from datetime import datetime
import fcntl
import json
import math
from pathlib import Path
import subprocess

from integration.kitchen.data.files import digest, read, replace_json
from integration.kitchen.launch import ROOT, run_path
from .evaluate import trial
from .images import camera_rig

SCRIPT = ROOT/'scripts/kitchen_smolvla.sh'


def summarize(output, keys, rows, *, status='RUNNING', error=None):
    """Progress summary over every requested (case, seed) key, not only finished ones.

    Secrets of the L1 batch's version do not transfer: the unit here is a
    ``case:seed`` key, and ``requested`` must stay the full plan size so a
    partially finished batch is never read as a success rate.
    """
    counts = {name: sum(r['status'] == name for r in rows) for name in ('SUCCESS', 'FAILED', 'ERROR')}
    valid = counts['SUCCESS']+counts['FAILED']
    result = {'schema': 'kitchen_policy_long_eval_summary_v1', 'status': status, 'error': error,
              'requested': len(keys), 'completed': len(rows), 'pending': len(keys)-len(rows),
              'success': counts['SUCCESS'], 'failed': counts['FAILED'], 'errors': counts['ERROR'],
              'success_rate': counts['SUCCESS']/len(keys),
              'success_rate_among_valid': counts['SUCCESS']/valid if valid else None,
              'keys': list(keys), 'results': rows}
    replace_json(output/'summary.json', result)
    return result


def provenance(checkpoint, seeds, manifest):
    """Training seeds from the collection manifest and the checkpoint digest.

    The manifest is the batch that produced the training dataset, so its seeds
    are exactly the initial states the policy saw. Rejecting an overlap, rather
    than trusting the operator's seed arithmetic, is the point of the check.
    """
    rows = read(manifest)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'Not a collection manifest: {manifest}')
    qualified = [row for row in rows if row.get('status') == 'QUALIFIED_EXPERT']
    training_seeds = {int(row['seed']) for row in qualified}
    overlap = set(seeds) & training_seeds
    if overlap:
        raise ValueError(f'Evaluation seeds occur in training: {sorted(overlap)}')
    from .openpi_backend import checkpoint_digest
    model_sha, stats_files = checkpoint_digest(checkpoint)
    return {'format': 'openpi', 'manifest': str(manifest), 'manifest_sha256': digest(manifest),
            'manifest_episodes': len(qualified),
            'training_seed_min': min(training_seeds), 'training_seed_max': max(training_seeds),
            'model_sha256': model_sha, 'norm_stats_files': stats_files,
            'camera_rig': camera_rig()}


def source_for(case_id, manifest):
    """One qualified trajectory of ``case_id``; only its scene and task are used."""
    for row in read(manifest):
        if row.get('case_id') != case_id or row.get('status') != 'QUALIFIED_EXPERT':
            continue
        report = run_path(row['report'])
        if row.get('report_sha256') and digest(report) != row['report_sha256']:
            raise ValueError(f'Manifest report hash mismatch: {report}')
        trajectory = run_path(row['trajectory'])
        if not trajectory.is_file():
            raise ValueError(f'Missing trajectory: {trajectory}')
        return trajectory
    raise ValueError(f'No qualified trajectory for {case_id}')


def evaluate(args):
    checkpoint = args.checkpoint.resolve()
    manifest = run_path(args.manifest)
    cases = []
    for case_id in args.cases:
        source = source_for(case_id, manifest)
        # ffmpeg's drawtext filter splits its options on ':', so the rollout's own
        # --output path must not contain the case id's colons. Keep the real
        # case_id in the plan and receipts, use a sanitized directory name only.
        cases.append({'case_id': case_id, 'slug': case_id.replace(':', '_'),
                      'source': str(source)})
    seeds = list(range(args.seed_start, args.seed_start+args.episodes))
    identity = provenance(checkpoint, seeds, manifest)
    output = args.output or Path(f'/tmp/kitchen_long_eval_{datetime.now():%Y%m%d_%H%M%S_%f}')
    plan = {'schema': 'kitchen_policy_long_eval_plan_v1', 'cases': cases, 'seeds': seeds,
            'checkpoint': str(checkpoint), 'seconds': args.seconds, 'clock': args.clock,
            'replan_remaining': args.replan_remaining, 'rtc': args.rtc,
            'criteria': args.criteria, 'guard_mode': args.guard_mode, 'limits': args.limits,
            'video': args.video, 'review_video': args.review_video,
            'review_wrist_size': args.review_wrist_size, 'audit': args.audit,
            'host': args.host, 'port': args.port, 'identity': identity,
            'adapter_sources': {p.name: digest(p) for p in Path(__file__).parent.glob('*.py')}}
    if args.resume and not (output/'plan.json').is_file():
        raise ValueError('--resume requires an existing batch plan and explicit --output')
    output.mkdir(parents=True, exist_ok=args.resume)
    with (output/'.evaluation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.resume:
            if read(output/'plan.json') != plan:
                raise ValueError('Checkpoint, inputs or evaluation settings changed; use a new batch')
        else:
            replace_json(output/'plan.json', plan)
            replace_json(output/'camera_rig.json', identity['camera_rig'])
        if camera_rig(output/'camera_rig.json') != identity['camera_rig']:
            raise ValueError('Batch camera rig changed')
        rows = []
        pending = []
        keys = [f'{case["case_id"]}:{seed}' for case in cases for seed in seeds]
        for case in cases:
            for seed in seeds:
                receipt = output/case['slug']/f'seed_{seed}'/'result.json'
                if receipt.exists():
                    rows.append({**read(receipt), 'case_id': case['case_id']})
                else:
                    pending.append((case, seed))
        summarize(output, keys, rows)
        print(json.dumps({'output': str(output), 'cases': len(cases), 'seeds': len(seeds),
                          'reused': len(rows), 'pending': len(pending)}), flush=True)
        try:
            for case, seed in pending:
                parent = output/case['slug']/f'seed_{seed}'
                parent.mkdir(parents=True, exist_ok=True)
                attempt = 1
                while (parent/f'attempt_{attempt:02d}').exists() or (parent/f'attempt_{attempt:02d}.log').exists():
                    attempt += 1
                directory = parent/f'attempt_{attempt:02d}'
                command = ['bash', str(SCRIPT), 'rollout', '--trajectory', case['source'],
                    '--initial-seed', str(seed), '--output', str(directory),
                    '--host', args.host, '--port', str(args.port), '--seconds', str(args.seconds),
                    '--clock', args.clock, '--replan-remaining', str(args.replan_remaining),
                    '--criteria', args.criteria, '--guard-mode', args.guard_mode,
                    '--limits', args.limits, '--camera-rig', str(output/'camera_rig.json')]
                if args.rtc:
                    command.append('--rtc')
                if args.video:
                    command.append('--video')
                if args.review_video:
                    command.append('--review-video')
                if args.review_wrist_size:
                    command.extend(['--review-wrist-size', args.review_wrist_size])
                if args.audit:
                    command.append('--audit')
                row = trial(command, directory, seed, identity['model_sha256'], args.episode_timeout)
                row['case_id'] = case['case_id']
                replace_json(parent/'result.json', row)
                rows.append(row)
                summarize(output, keys, rows)
                print(json.dumps(row, ensure_ascii=False), flush=True)
            result = summarize(output, keys, rows, status='COMPLETE')
        except BaseException as error:
            summarize(output, keys, rows,
                      status='INTERRUPTED' if isinstance(error, KeyboardInterrupt) else 'ERROR',
                      error=repr(error))
            raise
    report(output, cases, seeds, rows)
    print(json.dumps({'output': str(output), **{k: result[k] for k in (
        'requested', 'completed', 'success', 'failed', 'errors', 'success_rate')}}, ensure_ascii=False), flush=True)
    return 2 if result['errors'] else 0


def report(output, cases, seeds, rows):
    """Per-task table plus a flat video index, written beside summary.json."""
    by_seed = {(r['case_id'], r['seed']): r for r in rows}
    tasks = []
    videos = []
    for case in cases:
        task_rows = [by_seed.get((case['case_id'], seed)) for seed in seeds]
        done = [r for r in task_rows if r]
        clean = [r for r in done if (r.get('report') and read(Path(r['report'])).get('clean_success'))]
        tasks.append({'case_id': case['case_id'], 'source': case['source'],
                      'success': sum(r['status'] == 'SUCCESS' for r in done),
                      'failed': sum(r['status'] == 'FAILED' for r in done),
                      'errors': sum(r['status'] == 'ERROR' for r in done),
                      'clean_success': len(clean), 'completed': len(done), 'requested': len(seeds),
                      'mean_simulated_seconds': (
                          round(sum(r['simulated_seconds'] or 0 for r in done)/len(done), 2) if done else None)})
        for r in done:
            if not r.get('report'):
                continue
            episode = read(Path(r['report']))
            for key in ('video',):
                if episode.get(key):
                    videos.append({'case_id': case['case_id'], 'seed': r['seed'],
                                   'status': r['status'], 'kind': key, 'file': episode[key]})
            review = episode.get('review_video') or {}
            if review.get('file'):
                videos.append({'case_id': case['case_id'], 'seed': r['seed'],
                               'status': r['status'], 'kind': 'review_video', 'file': review['file']})
                for side, info in (episode.get('review_wrist_videos') or {}).items():
                    videos.append({'case_id': case['case_id'], 'seed': r['seed'],
                                   'status': r['status'], 'kind': f'review_{side}_wrist',
                                   'file': str(Path(review['file']).parent/info['file'])})
    result = {'schema': 'kitchen_policy_long_eval_report_v1', 'tasks': tasks, 'videos': videos}
    replace_json(output/'report.json', result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', nargs='+', required=True,
                        help='Case ids, e.g. kitchen_expert_v3:D09:banana:hotdog')
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--manifest', required=True,
                        help='Collection manifest.json of the training batch')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--seed-start', type=int, default=200000)
    parser.add_argument('--episodes', type=int, default=10)
    parser.add_argument('--seconds', type=float, default=200)
    parser.add_argument('--clock', choices=('lockstep', 'realtime', 'sync'), default='lockstep')
    parser.add_argument('--replan-remaining', type=int, default=40)
    parser.add_argument('--rtc', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--criteria', choices=('policy', 'expert'), default='policy')
    parser.add_argument('--guard-mode', choices=('stop', 'record'), default='record')
    parser.add_argument('--limits', choices=('training', 'default'), default='training')
    parser.add_argument('--video', action='store_true')
    parser.add_argument('--review-video', action='store_true')
    parser.add_argument('--review-wrist-size', default='512x512')
    parser.add_argument('--audit', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8001)
    parser.add_argument('--episode-timeout', type=float, default=1800)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    if (not 1 <= args.episodes <= 1000 or not 0 <= args.seed_start <= 2**32-args.episodes
            or not 1 <= args.port <= 65535 or not 1 <= args.replan_remaining < 50
            or args.resume and args.output is None
            or any(not math.isfinite(x) or x <= 0 for x in (args.seconds, args.episode_timeout))):
        parser.error('Invalid seeds, episode count, positive budgets or resume output')
    return evaluate(args)


if __name__ == '__main__':
    raise SystemExit(main())
