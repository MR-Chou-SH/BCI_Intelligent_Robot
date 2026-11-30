"""Sequential multi-case policy evaluation with rollout videos (long composite tasks).

One batch = several concrete cases x N fresh initial seeds per case. Unlike
``evaluate.py`` (one trajectory from a training run's manifest), this driver runs
every listed case against its own source trajectory, so D06-D09 delivery
composites can be evaluated side by side.

Fresh seeds are only legitimate where the expert's ``prepare`` is nothing but the
one-second initial settle: ``reset(seed)`` + 500 substeps then reproduces the
recorded initial state exactly (verified bit for bit). ``PolicyEnvironment``
enforces that. Seeds must also be absent from the training manifest; this driver
refuses the batch otherwise.

Each episode is a separate ``rollout`` process (as in ``evaluate.py``) so that a
crash, a guard stop or an encoder failure cannot contaminate the next episode.
Results are sealed per seed and ``summary.json`` is rewritten after every
episode, so ``--resume`` skips everything already finished.
"""
import argparse
from datetime import datetime
import fcntl
import json
import math
from pathlib import Path
import subprocess
import sys

from integration.kitchen.data.files import digest, read, replace_json
from integration.kitchen.launch import ROOT, run_path
from . import evaluate as batch
from .images import camera_rig
from .openpi_backend import checkpoint_digest

SCRIPT = ROOT/'scripts/kitchen_smolvla.sh'
ATTEMPTS = ROOT/'experiments/kitchen_platform_v3'


def training_seeds(manifest):
    """Every seed that produced a training episode, from the collection manifest."""
    rows = json.loads(Path(manifest).read_text())
    return {int(row['seed']) for row in rows if row.get('status') == 'QUALIFIED_EXPERT'}


def resolve_case(root, case_id):
    """Newest qualified expert attempt of one case id, e.g. kitchen_expert_v3:D09:banana:hotdog."""
    namespace, task, *parts = case_id.split(':')
    folder = root/('_'.join([namespace, task, *parts]))
    if not folder.is_dir():
        raise ValueError(f'No case directory for {case_id}: {folder}')
    candidates = sorted(folder.glob('sample_*/attempt_*/trajectory.h5'))
    if not candidates:
        raise ValueError(f'No qualified trajectory under {folder}')
    # sample_01 is the canonical fresh-state reference of a case.
    reference = sorted(folder.glob('sample_01/attempt_*/trajectory.h5'))
    return (reference or candidates)[0]


def identity(checkpoint, seeds, training):
    overlap = set(seeds) & training
    if overlap:
        raise ValueError(f'Evaluation seeds occur in training: {sorted(overlap)}')
    model_sha, stats_files = checkpoint_digest(checkpoint)
    return {'format': 'openpi', 'training_seed_count': len(training),
            'training_seed_min': min(training), 'training_seed_max': max(training),
            'model_sha256': model_sha, 'norm_stats_files': stats_files, 'camera_rig': camera_rig()}


def trial(command, directory, seed, model_sha, timeout, guard_mode):
    """One rollout process; task success and safety are reported separately.

    ``batch.trial`` treats "success with guard violations" as an inconsistency,
    which is correct for stop mode but wrong for record mode, where that outcome
    is exactly the thing worth reporting. Everything else (identity checks,
    sealed reports, timeout handling) is the same.
    """
    directory.parent.mkdir(parents=True, exist_ok=True)
    log = directory.with_suffix('.log')
    with log.open('x') as stream:
        process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                                   stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code, error = process.wait(timeout=timeout), None
        except subprocess.TimeoutExpired:
            error, code = f'Episode exceeded wall-clock budget {timeout}s', None
        finally:
            batch.stop_process(process)
    path = directory/'report.json'
    try:
        report = read(path) if path.is_file() else {}
    except (ValueError, OSError) as cause:
        report, error = {}, f'Invalid episode report: {cause}'
    if error is None:
        if (report.get('initial_seed') != seed
                or report.get('initial_state_mode') != 'fresh_research_seed'):
            error = 'Missing report or evaluation initial-state identity mismatch'
        elif report.get('status') == 'POLICY_ERROR':
            error = report.get('error') or 'Policy interface error'
        elif (report.get('policy') or {}).get('model_sha256') != model_sha:
            error = 'Evaluated model differs from requested checkpoint'
        elif report.get('status') == 'POLICY_SUCCESS' and code == 0 and report.get('task_success') is True:
            if guard_mode == 'stop' and report.get('guard_violations'):
                error = 'Inconsistent success with guard violations'
        elif not (report.get('status') == 'POLICY_FAILED' and code == 1
                  and report.get('task_success') is False):
            error = f'Unexpected rollout status/exit code: {report.get("status")}/{code}'
    status = 'ERROR' if error else ('SUCCESS' if report['task_success'] else 'FAILED')
    return {'seed': seed, 'status': status, 'error': error, 'exit_code': code,
            'report': str(path) if path.is_file() else None,
            'report_sha256': digest(path) if path.is_file() else None,
            'log': str(log), 'simulated_seconds': report.get('simulated_seconds'),
            'wall_seconds': report.get('wall_seconds'),
            'guard_violations': report.get('guard_violations') or [],
            'video': report.get('video'), 'video_error': report.get('video_error')}


def summarize(output, plan, rows):
    cases = {}
    for case_id in plan['cases']:
        case_rows = [r for r in rows if r['case'] == case_id]
        cases[case_id] = {
            'requested': plan['episodes'], 'completed': len(case_rows),
            'success': sum(r['status'] == 'SUCCESS' for r in case_rows),
            'failed': sum(r['status'] == 'FAILED' for r in case_rows),
            'errors': sum(r['status'] == 'ERROR' for r in case_rows),
            'clean_success': sum(bool(r.get('clean_success')) for r in case_rows),
            'mean_success_seconds': (
                sum(r['simulated_seconds'] for r in case_rows if r['status'] == 'SUCCESS')
                / max(1, sum(r['status'] == 'SUCCESS' for r in case_rows)))
            if any(r['status'] == 'SUCCESS' for r in case_rows) else None}
    total = sum(v['completed'] for v in cases.values())
    requested = plan['episodes']*len(plan['cases'])
    result = {'schema': 'kitchen_policy_case_batch_summary_v1', 'status': 'COMPLETE' if total == requested else 'RUNNING',
              'requested': requested, 'completed': total, 'pending': requested-total,
              'success': sum(v['success'] for v in cases.values()),
              'failed': sum(v['failed'] for v in cases.values()),
              'errors': sum(v['errors'] for v in cases.values()),
              'success_rate': sum(v['success'] for v in cases.values())/requested,
              'cases': cases, 'results': rows}
    replace_json(output/'summary.json', result)
    return result


def evaluate(args):
    cases = list(dict.fromkeys(args.case))
    seeds_by_case = {case: list(range(args.seed_start, args.seed_start+args.episodes)) for case in cases}
    seeds = sorted({seed for group in seeds_by_case.values() for seed in group})
    sources = {case: resolve_case(args.case_root, case) for case in cases}
    training = training_seeds(args.training_manifest)
    model_identity = identity(args.checkpoint, seeds, training)

    output = args.output or Path(f'/home/user/data-staging/jiayu/BCI_DATA/'
                                 f'pi05_d09_eval_{datetime.now():%Y%m%d_%H%M%S}')
    plan = {'schema': 'kitchen_policy_case_batch_plan_v1', 'cases': cases, 'episodes': args.episodes,
            'seeds': {case: group for case, group in seeds_by_case.items()},
            'sources': {case: str(path) for case, path in sources.items()},
            'source_sha256': {case: digest(path) for case, path in sources.items()},
            'checkpoint': str(args.checkpoint), 'seconds': args.seconds, 'clock': args.clock,
            'replan_remaining': args.replan_remaining, 'execution_chunk': args.execution_chunk,
            'rtc': args.rtc, 'criteria': args.criteria,
            'guard_mode': args.guard_mode, 'host': args.host, 'port': args.port,
            'review_video': args.review_video, 'review_wrist_size': args.review_wrist_size,
            'episode_timeout': args.episode_timeout, 'identity': model_identity,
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
            replace_json(output/'camera_rig.json', model_identity['camera_rig'])

        rows, pending = [], []
        for case in cases:
            for seed in seeds_by_case[case]:
                receipt = output/f'case_{case.replace(":", "_")}'/f'seed_{seed}'/'result.json'
                if receipt.exists():
                    rows.append(read(receipt))
                else:
                    pending.append((case, seed, receipt))
        summarize(output, plan, rows)
        print(json.dumps({'output': str(output), 'requested': plan['episodes']*len(cases),
                          'reused': len(rows), 'pending': len(pending)}), flush=True)
        try:
            for case, seed, receipt in pending:
                parent = receipt.parent
                parent.mkdir(parents=True, exist_ok=True)
                attempt = 1
                while (parent/f'attempt_{attempt:02d}').exists():
                    attempt += 1
                directory = parent/f'attempt_{attempt:02d}'
                command = ['bash', str(SCRIPT), 'rollout', '--trajectory', str(sources[case]),
                           '--initial-seed', str(seed), '--output', str(directory),
                           '--host', args.host, '--port', str(args.port),
                           '--seconds', str(args.seconds), '--clock', args.clock,
                           '--replan-remaining', str(args.replan_remaining),
                           '--criteria', args.criteria, '--guard-mode', args.guard_mode]
                if args.execution_chunk is not None:
                    command += ['--execution-chunk', str(args.execution_chunk)]
                if args.rtc:
                    command.append('--rtc')
                if args.review_video:
                    command.append('--review-video')
                if args.review_wrist_size:
                    command += ['--review-wrist-size', args.review_wrist_size]
                row = trial(command, directory, seed, model_identity['model_sha256'],
                            args.episode_timeout, args.guard_mode)
                report = {}
                if row['report'] and Path(row['report']).is_file():
                    report = read(Path(row['report']))
                row.update({'case': case, 'clean_success': report.get('clean_success'),
                            'guard_violation_frames': report.get('guard_violation_frames'),
                            'inferences': report.get('inferences'),
                            'final_success_error': report.get('final_success_error'),
                            'review_video': (str(directory/'review.mp4')
                                             if (directory/'review.mp4').is_file() else None),
                            'review_wrist_videos': {
                                side: str(directory/f'review_{side}_wrist.mp4')
                                for side in ('left', 'right')
                                if (directory/f'review_{side}_wrist.mp4').is_file()}})
                replace_json(receipt, row)
                rows.append(row)
                summarize(output, plan, rows)
                print(json.dumps({k: row[k] for k in ('case', 'seed', 'status', 'simulated_seconds')},
                                 ensure_ascii=False), flush=True)
        except BaseException as error:
            result = summarize(output, plan, rows)
            replace_json(output/'summary.json', {**result, 'status': 'INTERRUPTED', 'error': repr(error)})
            raise
    result = summarize(output, plan, rows)
    print(json.dumps({k: result[k] for k in ('status', 'requested', 'completed', 'success', 'failed',
                                             'errors', 'success_rate')}, ensure_ascii=False), flush=True)
    return 2 if result['errors'] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', action='append', required=True,
                        help='case id, repeatable, e.g. kitchen_expert_v3:D09:banana:hotdog')
    parser.add_argument('--case-root', type=Path, default=ATTEMPTS/'collections/kitchen_v3_40pi_20261114/attempts')
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--training-manifest', type=Path, required=True,
                        help='collection manifest.json of the training set (seed provenance)')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--episodes', type=int, default=10)
    parser.add_argument('--seed-start', type=int, default=200000)
    parser.add_argument('--seconds', type=float, default=180)
    parser.add_argument('--clock', choices=('lockstep', 'realtime', 'sync'), default='lockstep')
    parser.add_argument('--replan-remaining', type=int, default=40)
    parser.add_argument('--execution-chunk', type=int, default=None,
                        help='with --clock sync: actions executed per inference (receding horizon), e.g. 25')
    parser.add_argument('--rtc', action='store_true')
    parser.add_argument('--criteria', choices=('policy', 'expert'), default='policy')
    parser.add_argument('--guard-mode', choices=('stop', 'record'), default='record')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8001)
    parser.add_argument('--review-video', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--review-wrist-size', default='512x512',
                        help='two high-resolution wrist videos, WIDTHxHEIGHT; empty to disable')
    parser.add_argument('--episode-timeout', type=float, default=900)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    if (not 1 <= args.episodes <= 1000 or not 1 <= args.port <= 65535
            or not 1 <= args.replan_remaining < 50
            or args.execution_chunk is not None and not 1 <= args.execution_chunk <= 50
            or args.clock == 'sync' and args.execution_chunk is None
            or args.resume and args.output is None
            or any(not math.isfinite(x) or x <= 0 for x in (args.seconds, args.episode_timeout))):
        parser.error('Invalid seeds, episode count, positive budgets or resume output')
    if not args.review_wrist_size:
        args.review_wrist_size = None
    return evaluate(args)


if __name__ == '__main__':
    raise SystemExit(main())
