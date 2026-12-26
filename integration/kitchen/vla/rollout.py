"""MuJoCo process: proprioception/RGB -> remote chunk inference -> bounded actions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import subprocess
import time
from .environment import PolicyEnvironment, ExpertPreparationFailed
from .protocol import PolicyClient, ChunkBuffer


CAPTION_FONT = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')


def caption_filter(output, name, width, header, prompt):
    """ffmpeg -vf: a black caption bar under the frame with task, settings, prompt and time.

    The bar is added below the image, so nothing in the scene is covered; rendered
    images and policy inputs are not modified, only the encoded video.
    """
    import textwrap
    size = max(9, round(width / 64))
    chars = max(20, int(width / (0.55 * size)) - 2)
    lines = textwrap.wrap(header, chars) + textwrap.wrap('Prompt: ' + prompt, chars)
    line_h = round(size * 1.3)
    bar = (len(lines) + 1) * line_h + size + size // 2
    bar += bar % 2  # yuv420p needs even dimensions
    text = Path(output) / f'caption_{name}.txt'
    text.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    font = f":fontfile='{CAPTION_FONT}'" if CAPTION_FONT.is_file() else ''
    pad = size // 2
    return (f"pad=iw:ih+{bar}:0:0:color=black,"
            f"drawtext=textfile='{text}':expansion=none:fontsize={size}:fontcolor=white:"
            f"line_spacing={line_h - size}:x={pad}:y=h-{bar}+{pad}{font},"
            f"drawtext=text='t %{{pts\\:hms}}   frame %{{n}}':fontsize={size}:fontcolor=yellow:"
            f"x={pad}:y=h-{line_h}-{pad // 2}{font}")


def caption_header(env, *, clock, replan, execution_chunk, rtc, pad_friction, pad_schedule, gripper_stiffness=None,
                   state_gap_correction=False):
    """Task id, scene seed and the execution settings that produced this video."""
    setting = [clock, f'exec {execution_chunk}' if execution_chunk else f'replan {replan}']
    if rtc:
        setting.append('RTC')
    if pad_schedule:
        setting.append('one-way friction ' + '/'.join(f"{pad_schedule[k]:g}" for k in ('lift', 'press', 'base')))
    elif pad_friction is not None:
        setting.append(f'pad friction {pad_friction:g}')
    if gripper_stiffness is not None:
        setting.append(f'gripper stiffness x{gripper_stiffness:g}')
    if state_gap_correction:
        setting.append('state gap correction')
    case_id = getattr(env, 'case_id', None) or env.case.get('case_id', env.case['task'])
    return '  |  '.join([env.case['task'], case_id, f"seed {getattr(env, 'scene_seed', None)}", ' '.join(setting)])


def run(trajectory, output, client, *, seconds=60, clock='realtime', replan=40, timeout=120, guard=True, video=False, audit=False, camera_rig=None, initial_seed=None, limits='training', guard_mode='stop', criteria='policy', pad_friction=None, review_video=False, review_size=(1600, 900), execution_chunk=None,
    rtc=False, pad_schedule=None, review_wrist_size=None, live=False, live_title='pi0.5 rollout', gripper_stiffness=None,
    state_gap_correction=False, prompt=None, stage_prompts=None, on_world=None, motion_scale=None):
    output = Path(output)
    if clock not in ('realtime', 'lockstep', 'sync'):
        raise ValueError('clock must be realtime, lockstep or sync')
    if execution_chunk is not None and not 1 <= execution_chunk <= 50:
        raise ValueError('execution_chunk must be1..50 (one model chunk is50 frames)')
    if clock == 'sync' and execution_chunk is None:
        raise ValueError('sync clock (receding horizon) needs execution_chunk')
    if limits == 'source':
        from .motion_limits import scale_for
        motion_scale = scale_for(Path(trajectory).with_name('report.json'))
        limits = 'training'
    output.mkdir(parents=True, exist_ok=False)
    try:
        env = PolicyEnvironment(trajectory, guard=guard, camera_rig=camera_rig, initial_seed=initial_seed, limits=limits,
                                guard_mode=guard_mode, criteria=criteria, pad_friction=pad_friction,
                                review_video=review_video, review_size=review_size, pad_schedule=pad_schedule,
                                review_wrist_size=review_wrist_size, live_view=live, gripper_stiffness=gripper_stiffness,
                                state_gap_correction=state_gap_correction, prompt=prompt,
                                stage_prompts=stage_prompts, motion_scale=motion_scale)
    except ExpertPreparationFailed as error:
        # The collection expert could not build this seed's initial scene; collection
        # would retry another seed. No policy action ran, so this is neither success
        # nor failure of the policy.
        report = {'schema': 'kitchen_policy_rollout_v1', 'trajectory_initial_state_source': str(trajectory),
                  'initial_state_mode': 'fresh_research_seed', 'initial_seed': initial_seed,
                  'status': 'PREPARATION_FAILED', 'task_success': False, 'error': str(error)}
        (output/'report.json').write_text(json.dumps(report, indent=2)+'\n')
        return report
    executor = ThreadPoolExecutor(max_workers=1)
    future = None
    encoder = review = viewer = None  # bound before try: cleanup must never mask the real error
    wrists = {}
    from .performance import PerformanceAudit
    performance = PerformanceAudit() if audit else None
    pending_observation = None
    boundary = False
    report = {'schema': 'kitchen_policy_rollout_v1', 'trajectory_initial_state_source': str(trajectory),
              'initial_state_mode': 'recorded' if initial_seed is None else 'fresh_research_seed',
              'initial_seed': initial_seed, 'initialization_hash': env.platform.episode['initialization_hash'],
              'replan_remaining': replan, 'action_hz': 25,
              'task_success': False, 'clock': clock, 'guard_enabled': guard, 'guard_mode': guard_mode,
              'controller_limits': getattr(env, 'limits', None), 'criteria': getattr(env, 'criteria', None),
              'grip': getattr(env, 'grip', None), 'execution_chunk': execution_chunk, 'rtc_requested': rtc,
              'preparation': getattr(env, 'preparation', None),
              'prompt_source': getattr(env, 'prompt_source', None),
              'stage_prompts': getattr(env, 'stage_prompts', None),
              'stage_changes': getattr(env, 'stage_changes', None),
              'inferences': 0, 'queue_underrun_frames': 0, 'expired_chunks': 0}
    started = time.perf_counter()
    try:
        if video or review_video or review_wrist_size is not None or live:
            header = caption_header(env, clock=clock, replan=replan, execution_chunk=execution_chunk, rtc=rtc,
                                    pad_friction=pad_friction, pad_schedule=pad_schedule,
                                    gripper_stiffness=gripper_stiffness,
                                    state_gap_correction=state_gap_correction)
            report['caption'] = {'header': header, 'prompt': env.prompt}

        def captioned(name, width):
            return ['-vf', caption_filter(output, name, width, header, env.prompt)]

        if review_video:
            c = env.review.config
            review = subprocess.Popen(['ffmpeg', '-loglevel', 'error', '-n', '-f', 'rawvideo',
                '-pixel_format', 'rgb24', '-video_size', f"{c['width']}x{c['height']}",
                '-framerate', '25', '-i', 'pipe:0', *captioned('review', c['width']),
                '-an', '-c:v', 'libx264', '-crf', '18',
                '-preset', 'medium', '-pix_fmt', 'yuv420p', str(output/'review.mp4')], stdin=subprocess.PIPE)
            report['review_video'] = {'file': 'review.mp4', 'camera': env.REVIEW_VIEW,
                                      'width': c['width'], 'height': c['height']}
        if live:
            first = env.live_frame()
            viewer = subprocess.Popen(['ffplay', '-loglevel', 'error', '-f', 'rawvideo', '-pixel_format', 'rgb24',
                '-video_size', f'{first.shape[1]}x{first.shape[0]}', '-framerate', '25',
                *captioned('live', first.shape[1]),
                '-fflags', 'nobuffer', '-flags', 'low_delay', '-framedrop', '-autoexit',
                '-window_title', live_title, '-i', 'pipe:0'], stdin=subprocess.PIPE)
            report['live_view'] = {'width': int(first.shape[1]), 'height': int(first.shape[0]),
                                   'paced_by': clock}
        if review_wrist_size is not None:
            report['review_wrist_videos'] = {}
            for side, camera in env.review_wrists.items():
                c, name = camera.config, f'review_{side}_wrist.mp4'
                wrists[side] = subprocess.Popen(['ffmpeg', '-loglevel', 'error', '-n', '-f', 'rawvideo',
                    '-pixel_format', 'rgb24', '-video_size', f"{c['width']}x{c['height']}",
                    '-framerate', '25', '-i', 'pipe:0', *captioned(f'{side}_wrist', c['width']),
                    '-an', '-c:v', 'libx264', '-crf', '18',
                    '-preset', 'medium', '-pix_fmt', 'yuv420p', str(output/name)], stdin=subprocess.PIPE)
                report['review_wrist_videos'][side] = {'file': name, 'camera': f'{side}_wrist',
                                                       'width': c['width'], 'height': c['height']}
        if video:
            # All enabled policy cameras side by side: exactly the images the policy receives.
            mosaic = env.policy_views_frame()
            encoder = subprocess.Popen(['ffmpeg', '-loglevel', 'error', '-n', '-f', 'rawvideo',
                '-pixel_format', 'rgb24', '-video_size', f'{mosaic.shape[1]}x{mosaic.shape[0]}',
                '-framerate', '25', '-i', 'pipe:0', *captioned('rollout', mosaic.shape[1]),
                '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                str(output/'rollout.mp4')], stdin=subprocess.PIPE)
        buffer = ChunkBuffer()

        def rtc_request(chunks, now, policy_client):
            """Server-side RTC: name the chunk still being executed and how much of it is used."""
            if not rtc:
                return {}
            executed = now - chunks.observed_frame
            # sync asks only once the chunk is used up, so it may name an exhausted chunk:
            # the server still holds all 50 of its actions and aligns from `executed`.
            if executed <= 0 or (clock != 'sync' and not chunks.remaining(now)):
                return {'chunk_id': 0, 'prefix_start': 0}
            return {'chunk_id': int(getattr(policy_client, 'chunk_id', 0)), 'prefix_start': int(executed)}

        # With a hard execution cap the next request must go out exactly one measured
        # latency before the cap runs out, so the new chunk starts when the old ends
        # (measured latency is ~5-6 frames; the first chunk is merged synchronously).
        lead = replan if execution_chunk is None else max(1, execution_chunk // 2)
        captured_at = time.perf_counter()
        if on_world:
            on_world(env.platform.world())
        initial = env.observation()
        if performance:
            performance.add('observation_ms', (time.perf_counter()-captured_at)*1000)
        actions, model = client.infer(initial, reset=True)
        buffer.merge(0, actions, model, 0, limit=execution_chunk)
        pending_observation, boundary = captured_at, True
        report['inferences'] += 1
        delay, last_progress = 0, time.monotonic()
        # First inference is a warmup before the simulation clock starts.
        deadline = time.perf_counter()
        while env.frame < math.ceil(seconds * 25):
            if future is not None and future.done():
                actions, model = future.result()
                elapsed = env.frame - observed
                delay = elapsed
                if execution_chunk is not None:
                    lead = max(1, min(elapsed + 1, execution_chunk - 1))
                old_action = buffer.get(env.frame)
                if not buffer.merge(observed, actions, model, env.frame, limit=execution_chunk):
                    report['expired_chunks'] += 1
                else:
                    pending_observation, boundary = requested_capture, True
                    if performance:
                        performance.replacement(old_action, buffer.get(env.frame))
                        performance.add('observation_age_frames', elapsed)
                report['inferences'] += 1
                future = None
            if clock == 'sync' and buffer.get(env.frame) is None:
                # Receding horizon: observe now, block on inference (physics paused), then
                # execute exactly execution_chunk actions from the chunk's own first action.
                captured_at = time.perf_counter()
                obs = env.observation()
                if performance:
                    performance.add('observation_ms', (time.perf_counter()-captured_at)*1000)
                actions, model = client.infer(obs, prefix=buffer.prefix(env.frame), delay=0,
                                              **rtc_request(buffer, env.frame, client))
                if not buffer.merge(env.frame, actions, model, env.frame, limit=execution_chunk):
                    raise RuntimeError('Synchronous chunk unexpectedly empty')
                pending_observation, boundary = captured_at, True
                if performance:
                    performance.add('observation_age_frames', 0)
                report['inferences'] += 1
            if clock != 'sync' and future is None and buffer.remaining(env.frame) <= lead:
                captured_at = time.perf_counter()
                obs = env.observation()
                if performance:
                    performance.add('observation_ms', (time.perf_counter()-captured_at)*1000)
                observed = env.frame
                future = executor.submit(client.infer, obs, prefix=buffer.prefix(env.frame), delay=delay,
                                         **rtc_request(buffer, env.frame, client))
                requested_at = time.monotonic()
                requested_capture = captured_at
            if future is not None and time.monotonic()-requested_at > timeout:
                raise TimeoutError('Policy inference deadline exceeded')
            action = buffer.get(env.frame)
            if action is None:
                if clock == 'lockstep':
                    # Pause wall-clock computation, NOT a synthetic simulated hold.
                    actions, model = future.result(timeout=timeout)
                    elapsed = env.frame - observed
                    delay = elapsed
                    if execution_chunk is not None:
                        lead = max(1, min(elapsed + 1, execution_chunk - 1))
                    if not buffer.merge(observed, actions, model, env.frame, limit=execution_chunk):
                        raise RuntimeError('Inference chunk entirely expired')
                    pending_observation, boundary = requested_capture, True
                    if performance:
                        performance.add('observation_age_frames', elapsed)
                    future = None
                    report['inferences'] += 1
                    action = buffer.get(env.frame)
                else:
                    report['queue_underrun_frames'] += 1
                    if time.monotonic()-last_progress > 10:
                        raise RuntimeError('No timely actions for10s; inference cannot sustain this control rate')
                    from robot_arm.kitchen.action_codec import encode
                    from integration.kitchen.data.lerobot_export import pack16
                    q, g = encode(env.platform.controller.reference)
                    action = pack16(q, g)
            else:
                last_progress = time.monotonic()
            if encoder:
                encoder.stdin.write(env.policy_views_frame().tobytes())
            main_frame = env.review_frame() if (review or viewer) else None
            if review and review_video:
                review.stdin.write(main_frame.tobytes())
            if viewer:
                try:
                    viewer.stdin.write(env.live_frame(main_frame).tobytes())
                except (BrokenPipeError, OSError):
                    viewer = None  # window closed: keep the rollout running
                    report['live_view']['closed_at_frame'] = env.frame
            for side, process in wrists.items():
                process.stdin.write(env.review_wrist_frame(side).tobytes())
            applied_at = time.perf_counter()
            if clock == 'realtime' and performance:
                performance.add('schedule_lateness_ms', max(0., applied_at-deadline)*1000)
            if performance:
                previous = env.platform.controller.reference.copy()
                if pending_observation is not None:
                    performance.add('warmup_observation_to_apply_ms' if env.frame == 0 else 'observation_to_apply_ms',
                                    (applied_at-pending_observation)*1000)
            success = env.step(action)
            if on_world:
                on_world(env.platform.world())
            if performance:
                controller = env.platform.controller
                side = 'left' if env.case['task'] == 'L1' else 'right'
                performance.step(applied_at, time.perf_counter()-applied_at, previous, controller.reference,
                                 env.platform.scene.data.qvel[list(env.platform.scene.arms[side].dofs)], boundary)
            pending_observation, boundary = None, False
            if success or env.platform.controller.stopped:
                report['task_success'] = success
                break
            if clock == 'realtime':
                # Do not execute a burst of steps to catch up after rendering or
                # scheduling overruns. Report the overrun, then resume25Hz pacing.
                deadline = max(deadline+.04, time.perf_counter())
                time.sleep(max(0., deadline-time.perf_counter()))
        report['status'] = 'POLICY_SUCCESS' if report['task_success'] else 'POLICY_FAILED'
    except Exception as error:
        report.update(status='POLICY_ERROR', error=repr(error))
    finally:
        report.update(wall_seconds=time.perf_counter()-started, simulated_seconds=env.frame/25,
                      rate_limited_frames=env.rate_limited_frames, guard_violations=env.guard_violations,
                      guard_violation_frames=getattr(env, 'guard_violation_frames', len(env.guard_violations)),
                      clean_success=bool(report['task_success'] and not env.guard_violations),
                      final_success_error=env.last_success_error, quality=env.quality.report(),
                      motion_scale=getattr(env, 'motion_scale', None),
                      motion_limits=getattr(env, 'motion_limits', None),
                      policy=getattr(client, 'metadata', None))
        report['action_limits'] = env.action_limits.report()
        if getattr(env, 'audit', None) is not None:
            report['relaxed_audit_peaks'] = env.audit.report()
        if getattr(env, 'pad_schedule', None) is not None:
            report['pad_friction_schedule'] = env.pad_schedule.report()
        executor.shutdown(wait=True, cancel_futures=True)
        if performance:
            report['performance'] = performance.report(client)
        if viewer:
            try:
                viewer.stdin.close()
            except OSError:
                pass
        for side, process in wrists.items():
            try:
                process.stdin.close()
                if process.wait(timeout=60):
                    report[f'review_{side}_wrist_error'] = f'Encoder exit{process.returncode}'
            except (OSError, subprocess.TimeoutExpired) as error:
                process.kill()
                process.wait(timeout=10)
                report[f'review_{side}_wrist_error'] = repr(error)
        if review:
            try:
                review.stdin.close()
                status = review.wait(timeout=60)
                if status:
                    report['review_video_error'] = f'Encoder exit{status}'
            except (OSError, subprocess.TimeoutExpired) as error:
                review.kill()
                review.wait(timeout=10)
                report['review_video_error'] = repr(error)
        if encoder:
            try:
                encoder.stdin.close()
                status = encoder.wait(timeout=20)
                if status:
                    report['video_error'] = f'Encoder exit{status}'
                else:
                    report['video'] = str(output/'rollout.mp4')
            except (OSError, subprocess.TimeoutExpired) as error:
                encoder.kill()
                encoder.wait(timeout=10)
                report['video_error'] = repr(error)
        env.close()
        (output/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    return report


def parse_schedule(text):
    """'lift:press:base[:threshold_n]' -> dict, or None."""
    if text is None:
        return None
    parts = text.split(':')
    if len(parts) not in (3, 4):
        raise ValueError('--pad-schedule must be lift:press:base[:threshold_n]')
    return dict(zip(('lift', 'press', 'base', 'threshold_n'), (float(p) for p in parts)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--trajectory', type=Path)
    source.add_argument('--case-id', help='Direct simulation case, e.g. kitchen_expert_v3:L1:apple (requires --initial-seed)')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8001)
    parser.add_argument('--prompt', default=None,
                        help="override the instruction sent to the policy (default: the episode's coarse instruction); "
                             "training mixed coarse with per-stage instructions, so a stage instruction here tests whether "
                             "a long task runs on into later stages only because of the coarse prompt")
    parser.add_argument('--stage-prompt', action='append', default=None, metavar='INSTRUCTION',
                        help='one instruction per stage of the composite, repeatable in chain order; swaps when the '
                             'stage predicate first holds (reproduces training\'s fine-instruction mode)')
    parser.add_argument('--seconds', type=float, default=60)
    parser.add_argument('--clock', choices=['lockstep', 'realtime', 'sync'], default='realtime',
                        help='sync = receding horizon: observe, infer with physics paused, execute exactly --execution-chunk actions')
    parser.add_argument('--replan-remaining', type=int, default=40)
    parser.add_argument('--rtc', action='store_true',
                        help='ask the policy server to constrain each chunk against the one being executed (openpi GUIDED)')
    parser.add_argument('--execution-chunk', type=int,
                        help='Frames executed per model chunk (1..50). sync: exactly this many from the chunk start; realtime/lockstep: a cap, with the re-plan lead derived from the measured latency (--replan-remaining ignored)')
    parser.add_argument('--timeout', type=float, default=120)
    parser.add_argument('--video', action='store_true',
                        help='Record every policy camera side by side (the exact 224x224 inputs), 25 fps, playback 1x')
    parser.add_argument('--review-video', action='store_true',
                        help='Also record a full-resolution v3_main55 review video (not a policy input)')
    parser.add_argument('--review-size', default='1600x900', help='review video WIDTHxHEIGHT')
    parser.add_argument('--live', action='store_true',
                        help='open a live window (main view + both wrists); realtime clock plays it at true speed')
    parser.add_argument('--review-wrist-size', default=None,
                        help='also record both wrist cameras at WIDTHxHEIGHT, e.g. 1024x1024 (not a policy input)')
    parser.add_argument('--audit', action='store_true', help='Summarize inference latency, scheduling and motion continuity')
    parser.add_argument('--camera-rig', type=Path, help='Rig JSON, must match checkpoint; default 224x224 v3_vla224 global + left wrist; cameras_c512.json for view-C checkpoints')
    parser.add_argument('--initial-seed', type=int,
                        help='evaluate a fresh research seed instead of the recorded training initial state; '
                             'R1-R4 and loaded B1 first run the collection expert\'s prepare() for that seed')
    policy_limits = parser.add_mutually_exclusive_group()
    policy_limits.add_argument('--motion-scale', help='auto reads the trajectory report, or specify a scale in [1,4]')
    policy_limits.add_argument('--limits', choices=('training', 'default'), default='training',
                        help='training: 4x relaxed controller and audit that recorded the data; default: conservative controller')
    parser.add_argument('--pad-schedule', default=None,
                        help='one-way pad friction lift:press:base[:threshold_n], e.g. 3.0:0.3:0.9 -- strong while the pads carry an object up, weak while they drag/press it down')
    parser.add_argument('--state-gap-correction', dest='state_gap_correction', action=argparse.BooleanOptionalAction,
                        default=True,
                        help='report the gripper opening at the trained pad load, undoing the extra indentation a stiffer servo '
                             'causes (default on; --no-state-gap-correction to measure the raw gap)')
    parser.add_argument('--gripper-stiffness', type=float, default=2.0,
                        help='multiply both gripper servo gains (trained 1 N/mm; default 2: 19/20 on L1 20-seed sync exec25, '
                             'x1 17/20, x3 13/20, x5 3/20)')
    parser.add_argument('--pad-friction', type=float, default=None,
                        help='gripper pad friction for the episode (default: keep the training value 0.9; 2.0 measured 16/20 vs 18/20 on L1)')
    parser.add_argument('--criteria', choices=('policy', 'expert'), default='policy',
                        help='policy: 0.5 s released-on-tray window, 5 mm finger tolerance; expert: strict data-acceptance criteria')
    parser.add_argument('--guard-mode', choices=('stop', 'record'), default='stop',
                        help='stop: end the episode at the first safety violation; record: keep running, report task success and violations separately')
    args = parser.parse_args()
    if (args.seconds <= 0 or args.timeout <= 0 or not 1 <= args.replan_remaining < 50
            or args.initial_seed is not None and not 0 <= args.initial_seed < 2**32):
        parser.error('Invalid positive rollout budget/replan threshold')
    if args.case_id is not None and (':' not in args.case_id or args.initial_seed is None):
        parser.error('--case-id requires a namespaced case and --initial-seed')
    motion_scale = None
    if args.motion_scale == 'auto':
        if args.trajectory is None:
            parser.error('--motion-scale auto requires --trajectory')
        args.limits = 'source'
    elif args.motion_scale is not None:
        try:
            motion_scale = float(args.motion_scale)
        except ValueError:
            parser.error('--motion-scale must be auto or a number in [1,4]')
        if not 1. <= motion_scale <= 4.:
            parser.error('--motion-scale must be auto or a number in [1,4]')
    report = run(args.case_id or args.trajectory, args.output, PolicyClient(args.host, args.port, args.timeout),
                 seconds=args.seconds, clock=args.clock, replan=args.replan_remaining, timeout=args.timeout, video=args.video, audit=args.audit, camera_rig=args.camera_rig, initial_seed=args.initial_seed, limits=args.limits, guard_mode=args.guard_mode, criteria=args.criteria, execution_chunk=args.execution_chunk, rtc=args.rtc,
                 pad_friction=args.pad_friction, pad_schedule=parse_schedule(args.pad_schedule), review_video=args.review_video,
                 review_size=tuple(int(v) for v in args.review_size.lower().split('x')),
                 live=args.live, live_title=f'pi0.5 {args.clock} seed {args.initial_seed}',
                 gripper_stiffness=args.gripper_stiffness, state_gap_correction=args.state_gap_correction,
                 prompt=args.prompt, stage_prompts=args.stage_prompt, motion_scale=motion_scale,
                 review_wrist_size=None if args.review_wrist_size is None
                 else tuple(int(v) for v in args.review_wrist_size.lower().split('x')))
    print(json.dumps(report))
    if report.get('status') == 'PREPARATION_FAILED':
        return 3
    return 0 if report['task_success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
