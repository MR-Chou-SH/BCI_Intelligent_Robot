"""Single-owner policy execution on existing bounded FR3/UMI control.

This environment owns a private KitchenPlatform, never the public server or real
hardware. Policy output goes through the existing controller's rate/position
limits, not IK or the expert's phase scheduler. No object state changes in step.

Limits (``limits``): ``'training'`` (default) uses the controller and safety
criterion that recorded the training data -- direct-fast/adaptive experts run on a
private controller relaxed 4x after the unrecorded preparation and are checked by
the relaxed 25Hz audit (collect_experts.one_case). ``'default'`` keeps the
conservative controller (0.7 rad/s, 0.12 m/s TCP) and the 15/40 N contact guard.
An explicit motion_scale selects the collection factor. A factor of 1 keeps the
conservative controller, while the training default remains DIRECT_FAST_FACTOR.
Both are simulation settings, not real FR3 certification.

Grip (``pad_friction`` / ``pad_schedule``): pad friction of both gripper pads, applied
to the compiled model in memory AFTER the scene identity check (the recorded scenes
use 0.9; model.py sets it at build time and its value is part of every episode's
compiled-model hash). A number fixes it for the whole episode. ``pad_schedule`` (a
dict of ``lift`` / ``press`` / ``base`` / ``threshold_n``) switches it per control
frame instead: one-way friction, strong while the pads carry an object up, weak
while they drag or press it down (see pad_friction.py). ``None`` keeps the training value. Contact forces are still
audited, so a firmer grip does not license harder pushes.

Review video (``review_video``, ``review_size``): an extra camera recorded beside the
policy's own 224x224 views, using the existing review preset ``v3_main55`` (the same
framing the collection review videos use); ``review_wrist_size`` adds both wrist
cameras at high resolution (same cameras and fields of view as the policy's 224x224
wrist views). Neither enters the policy input, so the
224x224 training contract is untouched.

Criteria (``criteria``, see criteria.py): ``'policy'`` (default) judges task
completion with a 0.5 s released-on-tray window and a 5 mm finger tolerance;
``'expert'`` uses the strict data-acceptance criteria.

Guard (``guard_mode``): ``'stop'`` (default) holds the controller at the first
violation, as collection rejects such data. ``'record'`` keeps the episode running
and only records violations, so task success and safety are reported separately.
"""
from pathlib import Path
import numpy as np
from integration.kitchen.data.lerobot_export import unpack16, policy_episode
from integration.kitchen.data.retiming_experiment import restored_platform
from integration.kitchen.data.replay import read_compact
from integration.kitchen.validation.quality import ExpertQuality
from integration.kitchen.validation.success import validate_initial, validate_skill, validate_final
from robot_arm.kitchen.action_codec import decode
from .observation import robot_state
from .images import CameraRig
from .protocol import rgb_encode
from .action_limits import ActionLimits


class ExpertPreparationFailed(RuntimeError):
    """The collection expert could not prepare this fresh seed (no policy episode ran)."""


class PolicyEnvironment:
    MAX_VIOLATION_DETAILS = 50
    # Preparation for fresh seeds of R1-R4 / loaded B1: the training batch's own
    # settings (kitchen_v3_40pi_20261114 plan.json: motion_profile 'faster').
    PREPARATION_MOTION_PROFILE = 'faster'
    PREPARATION_WALL_SECONDS = 600
    DEFAULT_PAD_FRICTION = 2.0
    DEFAULT_GRIPPER_STIFFNESS = 2.0
    TRAINING_PAD_FRICTION = 0.9
    REVIEW_VIEW = 'v3_main55'
    REVIEW_SIZE = (1600, 900)
    LIVE_HEIGHT = 900
    WRISTS = ('left', 'right')

    def __init__(self, trajectory, *, render=True, guard=True, camera_rig=None, initial_seed=None,
                 limits='training', guard_mode='stop', criteria='policy', pad_friction=DEFAULT_PAD_FRICTION,
                 review_video=False, review_size=REVIEW_SIZE, pad_schedule=None, review_wrist_size=None,
                 live_view=False, gripper_stiffness=2.0, state_gap_correction=True, prompt=None,
                 stage_prompts=None, motion_scale=None):
        import json
        if gripper_stiffness is not None and not 0.5 <= gripper_stiffness <= 20.:
            raise ValueError('gripper_stiffness must be in [0.5, 20] (multiple of the trained gain) or None')
        if limits not in ('training', 'default'):
            raise ValueError('limits must be training or default')
        if motion_scale is not None and (limits != 'training' or not 1 <= motion_scale <= 4):
            raise ValueError('motion_scale requires training limits and a factor in [1,4]')
        if guard_mode not in ('stop', 'record'):
            raise ValueError('guard_mode must be stop or record')
        if type(state_gap_correction) is not bool:
            raise ValueError('state_gap_correction must be a bool')
        if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
            raise ValueError('prompt override must be a non-empty string')
        if stage_prompts is not None:
            if prompt is not None:
                raise ValueError('Use either a single prompt or staged prompts, not both')
            if not isinstance(stage_prompts, (list, tuple)) or not stage_prompts:
                raise ValueError('stage_prompts must be a non-empty sequence of instructions')
            if any(not isinstance(item, str) or not item.strip() for item in stage_prompts):
                raise ValueError('every staged instruction must be a non-empty string')
        from .criteria import CRITERIA
        if criteria not in CRITERIA:
            raise ValueError('criteria must be policy or expert')
        if pad_friction is not None and type(pad_friction) not in (int, float) or (
                pad_friction is not None and not 0.1 <= pad_friction <= 10.):
            raise ValueError('pad_friction must be in [0.1, 10] or None')
        self.criteria = CRITERIA[criteria]
        from integration.kitchen.tasks.catalog import ATOMIC, known_cases
        from integration.kitchen.tasks.execution import preparation_is_initial_settle
        from integration.kitchen.tasks.language import coarse_instruction

        is_case_id = isinstance(trajectory, str) and ':' in trajectory and not Path(trajectory).exists()
        if is_case_id:
            if initial_seed is None or type(initial_seed) is not int or not 0 <= initial_seed < 2**32:
                raise ValueError('Direct case_id PolicyEnvironment requires uint32 initial_seed')
            namespace = trajectory.split(':', 1)[0]
            matched = [c for c in known_cases(namespace) if c.get('case_id') == trajectory]
            if len(matched) != 1:
                raise ValueError(f'Unknown case_id: {trajectory!r}')
            self.case = dict(matched[0])
            task = self.case['task']
            self.composite = task not in ATOMIC
            settle_only = preparation_is_initial_settle(self.case)
            if self.composite and not settle_only:
                raise ValueError('Fresh initial seeds need a preparation that only settles; '
                                 f'{task} moves objects or the door during preparation')
            from robot_arm.kitchen.platform import KitchenPlatform
            self.platform = KitchenPlatform(layout='kitchen_v3_norice_candidate_013',
                                            seed=initial_seed,
                                            initialization_profile='research', data_root=None,
                                            record_physics=False)
            default_coarse_prompt = coarse_instruction(self.case)
            recorded_seed = initial_seed
        else:
            trajectory = Path(trajectory)
            ep = policy_episode(trajectory)
            data = read_compact(trajectory)
            report = json.loads(trajectory.with_name('report.json').read_text())
            self.case = data['task']
            task = self.case['task']
            self.composite = task not in ATOMIC
            # Fresh seeds: when the recorded episode's preparation is only the one-second
            # initial settle (L1/L2/R5, empty B1, D01/D02/D06-D09), reset(seed)+500
            # substeps reproduces the recorded initial state exactly. Atomic tasks whose
            # preparation opens the oven, loads it or loads the tray (R1-R4, loaded B1)
            # run the collection expert's own prepare() for the new seed instead, under
            # the same controller as collection (see _expert_preparation). Composites
            # with such a preparation (D03) stay recorded-only.
            settle_only = preparation_is_initial_settle(self.case)
            if initial_seed is not None and self.composite and not settle_only:
                raise ValueError('Fresh initial seeds need a preparation that only settles; '
                                 f'{task} moves objects or the door during preparation')
            if initial_seed is not None and (report['initialization_profile'] != 'research'
                    or type(initial_seed) is not int or not 0 <= initial_seed < 2**32):
                raise ValueError('Fresh initial seed requires research profile and uint32 seed')
            self.platform = restored_platform(data, None, report['initialization_profile'], report['seed'])
            default_coarse_prompt = ep['annotation']['coarse_instruction']
            recorded_seed = report['seed']
        self.camera, self.review = None, None
        try:
            self.preparation = None
            if initial_seed is not None and settle_only:
                # The preparation is exactly the existing one-second initial settle;
                # no expert actions or future recorded states enter this evaluation.
                from integration.kitchen.runtime.client import LocalPlannerClient
                client = LocalPlannerClient(self.platform)
                for method, args in (('reset', {'seed': initial_seed}),
                                     ('step', {'n_substeps': 500, 'detail': 'execution'})):
                    reply = client.call(method, args, mutating=True)
                    if not reply['ok']:
                        raise RuntimeError(f'Policy initial preparation failed: {reply}')
                self.preparation = {'mode': 'initial_settle'}
            elif initial_seed is not None:
                self.preparation = self._expert_preparation(initial_seed)
            self.initial_seed = initial_seed
            # Scene identity for captions: the fresh research seed, else the recorded one.
            self.scene_seed = initial_seed if initial_seed is not None else recorded_seed
            self.case_id = self.case.get('case_id', self.case['task'])
            self.grip = {**self._apply_grip(pad_friction), **self._apply_gripper_stiffness(gripper_stiffness),
                         'state_gap_correction': state_gap_correction}
            self.state_gap_correction = state_gap_correction
            self.gap_correction = None
            if state_gap_correction:
                from .observation import GapCorrection
                self.gap_correction = GapCorrection()
            self.pad_schedule = None
            if pad_schedule is not None:
                from .pad_friction import PadFrictionSchedule
                self.pad_schedule = PadFrictionSchedule(
                    self.platform.scene, self.platform.controller.devices.geom_sets,
                    **{k: v for k, v in dict(pad_schedule).items()})
                self.grip = {**self.grip, 'schedule': dict(pad_schedule)}
            self.action_limits = ActionLimits(self.platform.scene)
            validate_initial(self.platform.controller, self.case)
            self.limits, self.audit = self._apply_limits(limits, motion_scale)
            self.motion_scale = self.limits.get('scale', 1.)
            self.motion_limits = self.limits
            if self.criteria['name'] == 'policy':
                from .criteria import PolicyQuality, tray_targets
                self.quality = PolicyQuality(self.platform, tray_targets(self.case), self.criteria)
            else:
                self.quality = ExpertQuality(self.platform)
            self.quality.start(self.case['task'])
            # Default: the episode's coarse instruction, exactly as trained. An override
            # lets an evaluation issue one stage's instruction instead (see rollout --prompt).
            self.prompt = default_coarse_prompt if prompt is None else prompt
            self.prompt_source = 'episode_coarse' if prompt is None else 'override'
            # Staged instructions repeat training's fine-instruction mode: one instruction
            # per stage, swapped when the stage's own completion predicate first holds.
            from integration.kitchen.tasks.catalog import chain
            self.stage_prompts = list(stage_prompts) if stage_prompts is not None else None
            self.stage_skills = list(chain(self.case)) if self.stage_prompts else None
            if self.stage_prompts and len(self.stage_prompts) != len(self.stage_skills):
                raise ValueError(f'{len(self.stage_prompts)} staged instructions but the chain has '
                                 f'{len(self.stage_skills)} stages: {self.stage_skills}')
            self.stage_index, self.stage_changes = 0, []
            if self.stage_prompts:
                self.prompt = self.stage_prompts[0]
                self.prompt_source = 'staged'
            self.camera = CameraRig(self.platform.scene, camera_rig,
                                    devices=self.platform.controller.devices) if render else None
            self.review, self.review_wrists, self.live_wrists = None, {}, {}
            from .images import Camera

            def wrist_camera(side, width, height):
                return Camera(self.platform.scene, {'camera': f'{side}_wrist', 'width': width, 'height': height,
                                                    'zoom': 1., 'lookat': None},
                              devices=self.platform.controller.devices)

            if live_view:
                # Live window: main view + both wrists side by side (never a policy input).
                review_video = True
                self.live_wrists = {side: wrist_camera(side, self.LIVE_HEIGHT, self.LIVE_HEIGHT)
                                    for side in self.WRISTS}
            if review_wrist_size is not None:
                width, height = review_wrist_size
                if not (224 <= width <= 4096 and 224 <= height <= 4096):
                    raise ValueError('review_wrist_size out of range')
                self.review_wrists = {side: wrist_camera(side, width, height) for side in self.WRISTS}
            if review_video:
                from .images import Camera
                width, height = review_size
                if not (160 <= width <= 4096 and 90 <= height <= 4096):
                    raise ValueError('review_size out of range')
                self.review = Camera(self.platform.scene,
                                     {'camera': self.REVIEW_VIEW, 'width': width, 'height': height,
                                      'zoom': 1., 'lookat': None},
                                     devices=self.platform.controller.devices)
            self.frame, self.rate_limited_frames = 0, 0
            self.start_tick = self.platform.controller.tick
            self.guard, self.guard_violations = guard, []
            self.guard_mode, self.guard_violation_frames = guard_mode, 0
            self.last_success_error = None
        except BaseException:
            self.close()
            raise

    def observation(self):
        scene = self.platform.scene
        result = {'frame': self.frame,
                  'state': robot_state(scene, gap_correction=self.gap_correction).tolist(),
                  'prompt': self.prompt}
        if self.camera:
            result.update(images={key: rgb_encode(rgb) for key, rgb in self.camera.render_all().items()},
                          cameras=self.camera.contract)
        return result

    def review_frame(self):
        """Full-resolution review image, or None when review video is off."""
        return None if self.review is None else self.review.render()

    def live_frame(self, main=None):
        """Main review view (resized to LIVE_HEIGHT) next to both wrists, for a live window."""
        main = self.review_frame() if main is None else main
        if main.shape[0] != self.LIVE_HEIGHT:
            rows = np.linspace(0, main.shape[0] - 1, self.LIVE_HEIGHT).astype(int)
            cols = np.linspace(0, main.shape[1] - 1, round(main.shape[1] * self.LIVE_HEIGHT / main.shape[0])).astype(int)
            main = main[rows][:, cols]
        wrists = [self.live_wrists[side].render() for side in self.WRISTS if side in self.live_wrists]
        return np.ascontiguousarray(np.hstack([main, *wrists]))

    def review_wrist_frame(self, side='left'):
        """High-resolution wrist image, or None when wrist review is off."""
        camera = self.review_wrists.get(side)
        return None if camera is None else camera.render()

    def policy_views_frame(self):
        """Every enabled policy camera side by side (camera1|camera2|camera3), exactly as sent."""
        views = self.camera.render_all()
        return np.ascontiguousarray(np.hstack([views[key] for key in sorted(views)]))

    def step(self, action):
        controller = self.platform.controller
        if controller.stopped or controller.frame_step or self.platform.queue:
            raise RuntimeError('Policy environment not at an idle control boundary')
        joints, opening = unpack16(action)
        target = decode(joints, np.clip(opening, 0., 1.))
        accepted = controller.accept_joint_targets(target)
        self.action_limits.command(controller, action, target, accepted)
        if not np.allclose(target, accepted, atol=1e-8, rtol=0):
            self.rate_limited_frames += 1
        self.platform.advance(20, detail='execution')
        if self.pad_schedule is not None:
            self.pad_schedule.update()  # before the next frame's contacts are solved
        self.action_limits.measured()
        self.frame += 1
        if self.guard:
            self._guard()
        self._advance_stage()
        return self.success()

    def _guard(self):
        violations = self._violations()
        if not violations:
            return
        self.guard_violation_frames += 1
        room = max(0, self.MAX_VIOLATION_DETAILS - len(self.guard_violations))
        self.guard_violations.extend({**v, 'frame': self.frame} for v in violations[:room])
        if self.guard_mode == 'stop':
            self.platform.controller.hold('VLA_MEASURED_GUARD')

    def _apply_grip(self, pad_friction):
        """Raise the pad friction in memory; the compiled model and its hash stay untouched."""
        scene = self.platform.scene
        pads = [int(i) for arm in scene.arms.values() for i in arm.pad_geoms]
        before = sorted({float(scene.model.geom_friction[i, 0]) for i in pads})
        if pad_friction is not None:
            scene.model.geom_friction[pads, 0] = float(pad_friction)
        return {'pad_friction': pad_friction, 'training_pad_friction': self.TRAINING_PAD_FRICTION,
                'friction_before': before, 'pads': len(pads),
                'scope': 'in-memory model.geom_friction of the gripper pads; compiled model hash unchanged'}

    def _apply_gripper_stiffness(self, scale):
        """Scale both gripper position servos (force = kp * (target - tendon)) in memory.

        The trained scenes use kp = 1000 N/m (1 N per mm of closing error), so a gripper
        blocked by a fruit squeezes only a few newtons. Scaling kp (and the matching
        position bias) keeps every commanded target, opening and closing timing, but a
        blocked gripper squeezes ``scale`` times harder; forcerange (+-40 N) still caps it.
        A simulation-evaluation aid: the demonstrations were recorded at the trained gain.
        """
        model = self.platform.scene.model
        actuators = [int(arm.gripper_actuator) for arm in self.platform.scene.arms.values()]
        trained = sorted({float(model.actuator_gainprm[a, 0]) for a in actuators})
        if scale is not None:
            for a in actuators:
                kp = float(model.actuator_gainprm[a, 0])
                if not np.isclose(model.actuator_biasprm[a, 1], -kp):
                    raise ValueError('Gripper actuator is not a plain position servo')
                model.actuator_gainprm[a, 0] = kp * scale
                model.actuator_biasprm[a, 1] = -kp * scale
        return {'gripper_stiffness': scale, 'gripper_kp_trained_n_per_m': trained,
                'gripper_kp_n_per_m': sorted({float(model.actuator_gainprm[a, 0]) for a in actuators}),
                'gripper_force_limit_n': sorted({float(model.actuator_forcerange[a, 1]) for a in actuators})}

    def _expert_preparation(self, initial_seed):
        """Fresh-seed preparation by the collection expert, stopping where recording starts.

        Mirrors ``collect_experts.one_case`` up to ``start_state_recording``: reset to
        the research seed, then ``KitchenExpert.prepare(case)`` with the batch's motion
        profile on the ordinary (not relaxed) controller -- the same robot-executed
        door/oven/tray preparation that produced the training initial states, never
        shortened or teleported. The 4x relaxation and the audit are applied after it
        by ``_apply_limits``, exactly as direct-fast collection does. A seed whose
        preparation fails (the expert's own retry rule) raises
        ``ExpertPreparationFailed``; the driver then counts no episode for it.
        """
        from integration.kitchen.planning.common import ExpertFailure
        from integration.kitchen.planning.expert import KitchenExpert
        from integration.kitchen.runtime.client import LocalPlannerClient
        client = LocalPlannerClient(self.platform)
        reply = client.call('reset', {'seed': initial_seed}, mutating=True)
        if not reply['ok']:
            raise RuntimeError(f'Policy initial reset failed: {reply}')
        started = self.platform.controller.tick
        expert = KitchenExpert(self.platform, client, wall_seconds=self.PREPARATION_WALL_SECONDS,
                               motion_profile=self.PREPARATION_MOTION_PROFILE, funnel_profile="none")
        try:
            expert.prepare(self.case)
        except ExpertFailure as error:
            raise ExpertPreparationFailed(f'{self.case["case_id"]} seed {initial_seed}: {error}') from error
        if self.platform.controller.stopped:
            raise ExpertPreparationFailed(f'{self.case["case_id"]} seed {initial_seed}: '
                                          f'controller stopped during preparation')
        return {'mode': 'expert_prepare', 'motion_profile': expert.motion_profile,
                'preparation_seconds': (self.platform.controller.tick - started) / 500.,
                'stages': [e['stage'] for e in expert.events]}

    def _apply_limits(self, limits, motion_scale=None):
        """Relax only after preparation, as direct-fast collection does."""
        if limits == 'default' or motion_scale == 1.:
            return {'mode': 'default'}, None
        from integration.kitchen.data.collect_experts import DIRECT_FAST_FACTOR
        from integration.kitchen.data.speed_stress import Audit
        from .motion_limits import apply
        controller = self.platform.controller
        scale = DIRECT_FAST_FACTOR if motion_scale is None else motion_scale
        values = apply(controller, scale)
        tolerance = self.criteria['finger_soft_limit_tolerance_m']
        if tolerance is not None:  # evaluation tolerance; collection keeps relax()'s value
            values = {**values, 'finger_soft_limit_tolerance_m': tolerance}
        return {'mode': 'training', 'scale': scale, **values}, Audit(self.platform, values)

    def _violations(self):
        if self.audit is None:
            return self.platform.controller.contact_guard.inspect()
        try:
            self.audit.sample()  # raises on anything the training data would have been rejected for
        except RuntimeError as error:
            return [{'kind': 'relaxed_audit', 'error': str(error)}]
        return []

    def _advance_stage(self):
        """Swap to the next staged instruction once the current stage's predicate holds.

        Used only for evaluation with ``stage_prompts``; the default rollout keeps one
        coarse instruction for the whole episode, exactly as the exported data does.
        """
        if not self.stage_prompts or self.stage_index + 1 >= len(self.stage_prompts):
            return
        skill = self.stage_skills[self.stage_index]
        if skill in ('L1', 'L2') or skill in ('R5', 'heat_meal_state_dependent', 'B1'):
            from integration.kitchen.validation.success import validate_skill
            try:
                validate_skill(self.quality, skill.replace('heat_meal_state_dependent', 'R5'), self.case)
            except (ValueError, RuntimeError):
                return
        else:
            return
        self.stage_index += 1
        self.prompt = self.stage_prompts[self.stage_index]
        self.stage_changes.append({'frame': self.frame, 'stage': self.stage_index,
                                   'skill': self.stage_skills[self.stage_index], 'prompt': self.prompt})

    def success(self):
        """Task predicate; in 'record' mode safety violations are reported, not failed."""
        if self.platform.controller.stopped or (self.guard_mode == 'stop' and self.guard_violations):
            return False
        try:
            # Composite tasks are judged on their final state only: the policy has no stage
            # tracker, so per-skill milestones cannot be required without inventing one.
            if not self.composite:
                validate_skill(self.quality, self.case['task'], self.case)
            validate_final(self.quality, self.case)
            if self.composite and not self.quality.tilt_ok():
                raise ValueError('TRAY_TILT_LIMIT')
        except (ValueError, RuntimeError) as error:
            self.last_success_error = str(error)
            return False
        self.last_success_error = None
        return True

    def close(self):
        if getattr(self, 'review', None):
            self.review.close()
        for camera in (*getattr(self, 'review_wrists', {}).values(), *getattr(self, 'live_wrists', {}).values()):
            camera.close()
        if getattr(self, 'camera', None):
            self.camera.close()
        if getattr(self, 'platform', None):
            self.platform.close()
