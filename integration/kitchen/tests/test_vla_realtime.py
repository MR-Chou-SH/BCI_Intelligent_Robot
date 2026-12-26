"""Realtime queue exhaustion advances physics and controller limits remain visible."""
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import numpy as np


class RealtimePolicyTests(unittest.TestCase):
    def test_default_clock_advances_while_delayed_inference_has_no_actions(self):
        from integration.kitchen.vla.rollout import run
        release = threading.Event()
        class Env:
            def __init__(self, *args, **kwargs):
                self.frame = self.rate_limited_frames = 0
                self.guard_violations = []
                self.last_success_error = 'Not yet complete'
                self.platform = SimpleNamespace(controller=SimpleNamespace(stopped=False, reference=np.zeros(16)),
                                                episode={'initialization_hash':'fresh'})
                self.quality = SimpleNamespace(report=lambda: {})
                self.action_limits = SimpleNamespace(report=lambda: {})
            def observation(self): return {'frame':self.frame}
            def step(self, action):
                self.frame += 1
                if self.frame >= 5: release.set()
                return False
            def close(self): release.set()
        class Client:
            metadata = {}
            def infer(self, observation, *, reset=False, **kwargs):
                if reset: return np.zeros((2,16)), np.zeros((2,16))
                if not release.wait(timeout=1): raise TimeoutError('Physics did not advance during underrun')
                return np.zeros((50,16)), np.zeros((50,16))
        with tempfile.TemporaryDirectory() as temp, patch('integration.kitchen.vla.rollout.PolicyEnvironment', Env):
            report = run('unused.h5', Path(temp)/'rollout', Client(), seconds=.24, timeout=1.)
        self.assertEqual(report['clock'], 'realtime')
        self.assertEqual(report['replan_remaining'], 40)
        self.assertEqual(report['simulated_seconds'], .24)
        self.assertGreater(report['queue_underrun_frames'], 0)
        self.assertEqual(report['status'], 'POLICY_FAILED')

    def test_position_and_rate_limits_are_counted_separately(self):
        from robot_arm.kitchen.platform import KitchenPlatform
        from robot_arm.kitchen.action_codec import encode, decode
        from integration.kitchen.data.lerobot_export import pack16
        from integration.kitchen.vla.action_limits import ActionLimits
        platform = KitchenPlatform(layout='kitchen_v3_norice_candidate_013', seed=0)
        try:
            c = platform.controller
            audit = ActionLimits(platform.scene)
            joints, opening = encode(c.reference)
            action = pack16(joints, opening); action[0] = 100.; action[7] = 1.5
            target = decode(np.concatenate([action[:7], action[8:15]]), np.clip(action[[7,15]],0,1))
            accepted = c.accept_joint_targets(target)
            audit.command(c, action, target, accepted)
            audit.measured()
            report = audit.report()
            self.assertEqual(report['frames'], 1)
            self.assertEqual(report['arms']['left']['joint_position_clipped_frames'], 1)
            self.assertEqual(report['arms']['left']['joint_rate_limited_frames'], 1)
            self.assertEqual(report['arms']['left']['gripper_range_clipped_frames'], 1)
            self.assertEqual(report['arms']['right']['joint_position_clipped_frames'], 0)
        finally: platform.close()

    def test_request_frequency_is_distinct_from_service_latency(self):
        from integration.kitchen.vla.performance import PerformanceAudit
        client = SimpleNamespace(timings=[
            {'warmup':False,'frame':10,'started_at':1.,'client_ms':220.,'server_ms':210.},
            {'warmup':False,'frame':20,'started_at':1.4,'client_ms':220.,'server_ms':210.},
            {'warmup':False,'frame':30,'started_at':1.8,'client_ms':220.,'server_ms':210.}])
        report = PerformanceAudit().report(client)
        self.assertAlmostEqual(report['request_rate_wall_hz'],2.5)
        self.assertAlmostEqual(report['request_rate_sim_hz'],2.5)
        self.assertEqual(report['metrics']['steady_client_ms']['mean'],220.)


if __name__ == '__main__': unittest.main()


class TrainingLimitTests(unittest.TestCase):
    """The policy runs on the controller and audit that recorded its training data."""

    def _env(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        guard = SimpleNamespace(allowed=[], inspect=lambda: [{'kind': 'default_guard'}])
        guard.allow_device_contact = guard.allowed.append
        env.platform = SimpleNamespace(controller=SimpleNamespace(contact_guard=guard), scene=None)
        from integration.kitchen.vla.criteria import POLICY
        env.criteria = POLICY
        return env, guard

    def test_training_limits_reuse_direct_fast_relaxation_and_audit(self):
        env, guard = self._env()
        with patch('integration.kitchen.data.speed_stress.relax', return_value={'intentional_force_n': 160.}) as relax, \
                patch('integration.kitchen.data.speed_stress.Audit') as audit:
            limits, sampler = env._apply_limits('training')
        relax.assert_called_once_with(env.platform.controller, 4.)
        audited = {'intentional_force_n': 160., 'finger_soft_limit_tolerance_m': .005}
        audit.assert_called_once_with(env.platform, audited)
        self.assertEqual(limits, {'mode': 'training', 'scale': 4., **audited})
        self.assertEqual(guard.allowed, ['faucet_handle_geom', 'microwave_door_handle', 'microwave_start_geom'])
        env.audit = sampler
        sampler.sample.side_effect = RuntimeError('RELAXED_AUDIT: {"kind": "finger_joint_limit"}')
        self.assertEqual(env._violations(), [{'kind': 'relaxed_audit',
                                              'error': 'RELAXED_AUDIT: {"kind": "finger_joint_limit"}'}])
        sampler.sample.side_effect = None
        self.assertEqual(env._violations(), [])

    def test_explicit_collection_scale_reaches_only_the_private_controller(self):
        env, guard = self._env()
        self.assertEqual(env._apply_limits('training', 1.), ({'mode': 'default'}, None))
        self.assertEqual(guard.allowed, [])
        with patch('integration.kitchen.data.speed_stress.relax', return_value={}) as relax, \
                patch('integration.kitchen.data.speed_stress.Audit'):
            limits, _ = env._apply_limits('training', 2.5)
        relax.assert_called_once_with(env.platform.controller, 2.5)
        self.assertEqual(limits['scale'], 2.5)

    def test_auto_scale_uses_source_report(self):
        from integration.kitchen.vla import rollout
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'demo.h5'
            source.with_name('report.json').write_text('{"postprocessing":{"status":"DIRECT_FAST"}}')
            with patch.object(rollout, 'PolicyEnvironment', side_effect=rollout.ExpertPreparationFailed('test')) as env:
                rollout.run(source, Path(tmp) / 'run', None, limits='source')
            self.assertEqual(env.call_args.kwargs['motion_scale'], 4.)

    def test_default_limits_keep_the_conservative_guard(self):
        env, guard = self._env()
        limits, env.audit = env._apply_limits('default')
        self.assertEqual((limits, env.audit, guard.allowed), ({'mode': 'default'}, None, []))
        self.assertEqual(env._violations(), [{'kind': 'default_guard'}])

    def test_unknown_limits_are_rejected_before_loading(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        with self.assertRaises(ValueError):
            PolicyEnvironment('missing.h5', limits='fast')


class GuardModeTests(unittest.TestCase):
    """'record' reports safety violations without turning them into task failures."""

    def _env(self, mode):
        from integration.kitchen.vla.environment import PolicyEnvironment
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        controller = SimpleNamespace(stopped=False, holds=[])
        controller.hold = lambda reason: (controller.holds.append(reason), setattr(controller, 'stopped', True))
        env.platform, env.frame, env.guard_mode = SimpleNamespace(controller=controller), 7, mode
        env.guard_violations, env.guard_violation_frames = [], 0
        env._violations = lambda: [{'kind': 'relaxed_audit', 'error': 'finger_joint_limit'}]
        return env, controller

    def test_stop_mode_holds_at_the_first_violation(self):
        env, controller = self._env('stop')
        env._guard()
        self.assertEqual(controller.holds, ['VLA_MEASURED_GUARD'])
        self.assertEqual(env.guard_violations[0]['frame'], 7)
        self.assertFalse(env.success())

    def test_record_mode_keeps_running_and_task_success_is_still_judged(self):
        env, controller = self._env('record')
        env.quality, env.case = None, {'task': 'L1'}
        env.composite = False
        for frame in range(env.MAX_VIOLATION_DETAILS + 5):
            env.frame = frame
            env._guard()
        self.assertEqual(controller.holds, [])
        self.assertEqual(env.guard_violation_frames, env.MAX_VIOLATION_DETAILS + 5)
        self.assertEqual(len(env.guard_violations), env.MAX_VIOLATION_DETAILS)
        with patch('integration.kitchen.vla.environment.validate_skill'), \
                patch('integration.kitchen.vla.environment.validate_final'):
            self.assertTrue(env.success())

    def test_unknown_guard_mode_is_rejected_before_loading(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        with self.assertRaises(ValueError):
            PolicyEnvironment('missing.h5', guard_mode='ignore')


class PolicyCriteriaTests(unittest.TestCase):
    """Looser evaluation criteria redirect only tray checks of the task's own objects."""

    def _quality(self, placed_s):
        from integration.kitchen.vla.criteria import PolicyQuality, POLICY
        quality = PolicyQuality.__new__(PolicyQuality)
        quality.phase, quality.targets, quality.criteria = 'L1', ('apple',), dict(POLICY)
        quality.current = {'L1:apple:tray_placed': placed_s, 'L1:apple:tray': 0., 'L1:door:open': .6}
        return quality

    def test_half_second_released_on_tray_is_enough(self):
        self._quality(.52).require('apple:tray', 2.)
        with self.assertRaisesRegex(RuntimeError, 'apple:tray_placed'):
            self._quality(.40).require('apple:tray', 2.)

    def test_other_requirements_keep_their_strict_windows(self):
        quality = self._quality(5.)
        quality.require('door:open', .5)
        with self.assertRaisesRegex(RuntimeError, 'pear:tray'):
            quality.require('pear:tray', 2.)  # not a target of this task

    def test_expert_criteria_keep_collection_values_and_targets_follow_the_case(self):
        from integration.kitchen.vla.criteria import CRITERIA, tray_targets
        self.assertEqual(CRITERIA['expert']['tray_hold_s'], 2.)
        self.assertIsNone(CRITERIA['expert']['finger_soft_limit_tolerance_m'])
        self.assertEqual(tray_targets({'fruit': 'apple', 'meal': None}), ('apple',))
        self.assertEqual(tray_targets({'fruit': None, 'meal': 'burger'}), ('burger_container',))

    def test_expert_criteria_leave_the_audit_values_untouched(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        from integration.kitchen.vla.criteria import EXPERT
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        guard = SimpleNamespace(allow_device_contact=lambda name: None)
        env.platform, env.criteria = SimpleNamespace(controller=SimpleNamespace(contact_guard=guard)), EXPERT
        with patch('integration.kitchen.data.speed_stress.relax', return_value={'finger_soft_limit_tolerance_m': .002}), \
                patch('integration.kitchen.data.speed_stress.Audit') as audit:
            env._apply_limits('training')
        audit.assert_called_once_with(env.platform, {'finger_soft_limit_tolerance_m': .002})


class GripTests(unittest.TestCase):
    """Pad friction is changed in memory only, never in the compiled model."""

    def _env(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        import numpy as np
        model = SimpleNamespace(geom_friction=np.full((10, 3), .9))
        arms = {'left': SimpleNamespace(pad_geoms=(2, 3)), 'right': SimpleNamespace(pad_geoms=(6, 7))}
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        env.platform = SimpleNamespace(scene=SimpleNamespace(model=model, arms=arms))
        return env, model

    def test_default_raises_only_the_four_pad_pairs(self):
        env, model = self._env()
        grip = env._apply_grip(env.DEFAULT_PAD_FRICTION)
        self.assertEqual(grip['friction_before'], [.9])
        self.assertEqual(grip['pads'], 4)
        self.assertEqual(model.geom_friction[[2, 3, 6, 7], 0].tolist(), [2., 2., 2., 2.])
        self.assertEqual(model.geom_friction[[0, 1, 4, 5, 8, 9], 0].tolist(), [.9] * 6)

    def test_none_keeps_the_training_value(self):
        env, model = self._env()
        self.assertEqual(env._apply_grip(None)['friction_before'], [.9])
        self.assertEqual(model.geom_friction[:, 0].tolist(), [.9] * 10)

    def test_out_of_range_friction_is_rejected_before_loading(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        for bad in (0., 0.05, 11.):
            with self.assertRaises(ValueError):
                PolicyEnvironment('missing.h5', pad_friction=bad)


class PadFrictionScheduleTests(unittest.TestCase):
    """One-way pad friction: strong while carrying up, weak while dragging down."""

    def _schedule(self, forces, **values):
        from integration.kitchen.vla.pad_friction import PadFrictionSchedule
        from types import SimpleNamespace
        import numpy as np
        model = SimpleNamespace(geom_friction=np.full((10, 3), .9), geom_priority=np.zeros(10, int))
        arms = {'left': SimpleNamespace(pad_geoms=(1, 2)), 'right': SimpleNamespace(pad_geoms=(6, 7))}
        scene = SimpleNamespace(model=model, data=SimpleNamespace(ncon=0, contact=[]), arms=arms)
        schedule = PadFrictionSchedule(scene, {'apple': {3}}, **values)
        schedule.vertical_friction = lambda: dict(forces)
        return schedule, model

    def test_carrying_up_raises_friction_without_priority(self):
        schedule, model = self._schedule({'left': 1.5, 'right': 0.})
        state = schedule.update()
        self.assertEqual(state['left']['mode'], 'lift')
        self.assertEqual(model.geom_friction[[1, 2], 0].tolist(), [3., 3.])
        self.assertEqual(model.geom_priority[[1, 2]].tolist(), [0, 0])  # max() already picks 3.0
        self.assertEqual(model.geom_friction[[6, 7], 0].tolist(), [.9, .9])

    def test_dragging_down_lowers_friction_and_outranks_the_object(self):
        schedule, model = self._schedule({'left': -1.0, 'right': 0.})
        self.assertEqual(schedule.update()['left']['mode'], 'press')
        self.assertEqual(model.geom_friction[[1, 2], 0].tolist(), [.3, .3])
        self.assertEqual(model.geom_priority[[1, 2]].tolist(), [1, 1])

    def test_small_or_horizontal_forces_restore_the_training_contact_model(self):
        schedule, model = self._schedule({'left': -1.0, 'right': 0.})
        schedule.update()
        schedule.vertical_friction = lambda: {'left': .1, 'right': -.1}
        state = schedule.update()
        self.assertEqual({s: v['mode'] for s, v in state.items()}, {'left': 'base', 'right': 'base'})
        self.assertEqual(model.geom_friction[[1, 2, 6, 7], 0].tolist(), [.9] * 4)
        self.assertEqual(model.geom_priority[[1, 2, 6, 7]].tolist(), [0] * 4)

    def test_values_are_bounded_and_reported(self):
        from integration.kitchen.vla.pad_friction import PadFrictionSchedule
        with self.assertRaises(ValueError):
            self._schedule({'left': 0., 'right': 0.}, lift=11.)
        schedule, _ = self._schedule({'left': 2., 'right': -2.})
        schedule.update()
        report = schedule.report()
        self.assertEqual(report['hand_frames'], {'lift': 1, 'press': 1, 'base': 0})
        self.assertEqual(report['peak_upward_friction_on_objects_n'], 2.)


class LiveViewTests(unittest.TestCase):
    def test_live_frame_puts_resized_main_view_next_to_the_wrist(self):
        import numpy as np
        from integration.kitchen.vla.environment import PolicyEnvironment
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        env.LIVE_HEIGHT = 90
        env.review = SimpleNamespace(render=lambda: np.full((180, 320, 3), 7, np.uint8))
        env.live_wrists = {'left': SimpleNamespace(render=lambda: np.full((90, 90, 3), 8, np.uint8)),
                           'right': SimpleNamespace(render=lambda: np.full((90, 90, 3), 9, np.uint8))}
        frame = env.live_frame()
        self.assertEqual(frame.shape, (90, 160 + 90 + 90, 3))
        self.assertTrue((frame[:, :160] == 7).all() and (frame[:, 160:250] == 8).all() and (frame[:, 250:] == 9).all())
        self.assertTrue(frame.flags['C_CONTIGUOUS'])


class RecedingHorizonTests(unittest.TestCase):
    """--clock sync: observe at the switch frame, execute actions 0..N-1 of each new chunk."""

    def _run(self, rtc):
        import numpy as np
        from integration.kitchen.vla.rollout import run
        applied, requests = [], []

        class Env:
            def __init__(self, *args, **kwargs):
                self.frame = self.rate_limited_frames = 0
                self.guard_violations = []
                self.last_success_error = 'not yet'
                self.platform = SimpleNamespace(controller=SimpleNamespace(stopped=False, reference=np.zeros(16)),
                                                episode={'initialization_hash': 'h'})
                self.quality = SimpleNamespace(report=lambda: {})
                self.action_limits = SimpleNamespace(report=lambda: {})
            def observation(self): return {'frame': self.frame}
            def step(self, action):
                applied.append((self.frame, float(action[0])))
                self.frame += 1
                return False
            def close(self): pass

        class Client:
            metadata, chunk_id = {}, 0
            def infer(self, observation, *, reset=False, delay=0, **kwargs):
                requests.append((observation['frame'], delay, kwargs.get('chunk_id'), kwargs.get('prefix_start')))
                self.chunk_id += 1
                # action value = 1000 * observed frame + index inside the chunk
                chunk = (observation['frame'] * 1000 + np.arange(50, dtype=np.float32))[:, None].repeat(16, 1)
                return chunk, chunk.copy()

        with tempfile.TemporaryDirectory() as temp, patch('integration.kitchen.vla.rollout.PolicyEnvironment', Env):
            report = run('unused.h5', Path(temp) / 'r', Client(), seconds=1.2, clock='sync', execution_chunk=10, rtc=rtc)
        return report, applied, requests

    def test_each_chunk_starts_from_its_first_action_on_a_fresh_observation(self):
        report, applied, requests = self._run(rtc=False)
        self.assertEqual(len(applied), 30)
        self.assertEqual([frame for frame, *_ in requests], [0, 10, 20])
        self.assertTrue(all(delay == 0 for _, delay, *_ in requests))
        for frame, value in applied:
            observed = (frame // 10) * 10
            self.assertEqual(value, observed * 1000 + (frame - observed))
        self.assertEqual(report['inferences'], 3)

    def test_rtc_names_the_used_up_chunk_and_how_much_of_it_ran(self):
        _, _, requests = self._run(rtc=True)
        self.assertEqual([(cid, start) for _, _, cid, start in requests[1:]], [(1, 10), (2, 10)])

    def test_sync_requires_an_execution_length(self):
        from integration.kitchen.vla.rollout import run
        with self.assertRaises(ValueError):
            run('unused.h5', Path(tempfile.mkdtemp()) / 'r', None, clock='sync')


class CaptionTests(unittest.TestCase):
    def test_caption_wraps_long_prompts_into_an_even_bar_below_the_frame(self):
        from integration.kitchen.vla.rollout import caption_filter
        prompt = 'Wash the apple and place it on the serving tray. Then, heat the hamburger and place it on the serving tray.'
        with tempfile.TemporaryDirectory() as temp:
            vf = caption_filter(temp, 'rollout', 224, 'L1  |  kitchen_expert_v3:L1:apple  |  seed 100000  |  sync exec 25', prompt)
            text = (Path(temp) / 'caption_rollout.txt').read_text().splitlines()
        bar = int(vf.split('pad=iw:ih+')[1].split(':')[0])
        self.assertEqual(bar % 2, 0)
        self.assertTrue(text[0].startswith('L1'))
        self.assertTrue(any(line.startswith('Prompt: Wash') for line in text))
        self.assertTrue(all(len(line) <= 45 for line in text))  # wrapped for a 224 px frame
        self.assertIn('expansion=none', vf)  # prompts are shown literally, never as % expansions

    def test_header_names_task_case_seed_and_settings(self):
        from integration.kitchen.vla.rollout import caption_header
        env = SimpleNamespace(case={'task': 'D01', 'case_id': 'kitchen_expert_v3:D01:apple'}, case_id='kitchen_expert_v3:D01:apple',
                              scene_seed=2088)
        header = caption_header(env, clock='sync', replan=40, execution_chunk=25, rtc=True, pad_friction=None,
                                pad_schedule={'lift': 3., 'press': .3, 'base': .9})
        self.assertEqual(header, 'D01  |  kitchen_expert_v3:D01:apple  |  seed 2088  |  sync exec 25 RTC one-way friction 3/0.3/0.9')


class PolicyViewsVideoTests(unittest.TestCase):
    def test_video_shows_every_enabled_policy_camera_in_key_order(self):
        import numpy as np
        from integration.kitchen.vla.environment import PolicyEnvironment
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        views = {'observation.images.camera3': np.full((4, 4, 3), 3, np.uint8),
                 'observation.images.camera1': np.full((4, 4, 3), 1, np.uint8),
                 'observation.images.camera2': np.full((4, 4, 3), 2, np.uint8)}
        env.camera = SimpleNamespace(render_all=lambda: views)
        frame = env.policy_views_frame()
        self.assertEqual(frame.shape, (4, 12, 3))
        self.assertEqual([int(frame[0, x, 0]) for x in (0, 4, 8)], [1, 2, 3])  # global, left wrist, right wrist


class GripperStiffnessTests(unittest.TestCase):
    def _env(self):
        import numpy as np
        from integration.kitchen.vla.environment import PolicyEnvironment
        model = SimpleNamespace(actuator_gainprm=np.zeros((4, 10)), actuator_biasprm=np.zeros((4, 10)),
                                actuator_forcerange=np.tile([-40., 40.], (4, 1)))
        for a in (1, 3):
            model.actuator_gainprm[a, 0], model.actuator_biasprm[a, 1] = 1000., -1000.
        env = PolicyEnvironment.__new__(PolicyEnvironment)
        env.platform = SimpleNamespace(scene=SimpleNamespace(model=model, arms={
            'left': SimpleNamespace(gripper_actuator=1), 'right': SimpleNamespace(gripper_actuator=3)}))
        return env, model

    def test_scale_multiplies_gain_and_position_bias_of_both_grippers_only(self):
        env, model = self._env()
        report = env._apply_gripper_stiffness(3.)
        self.assertEqual(model.actuator_gainprm[[1, 3], 0].tolist(), [3000., 3000.])
        self.assertEqual(model.actuator_biasprm[[1, 3], 1].tolist(), [-3000., -3000.])
        self.assertEqual(model.actuator_gainprm[[0, 2], 0].tolist(), [0., 0.])
        self.assertEqual(report['gripper_kp_trained_n_per_m'], [1000.])
        self.assertEqual(report['gripper_force_limit_n'], [40.])

    def test_none_keeps_the_trained_gain(self):
        env, model = self._env()
        self.assertEqual(env._apply_gripper_stiffness(None)['gripper_kp_n_per_m'], [1000.])

    def test_out_of_range_is_rejected_before_loading(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        with self.assertRaises(ValueError):
            PolicyEnvironment('missing.h5', gripper_stiffness=50.)


class StateGapCorrectionTests(unittest.TestCase):
    def test_released_gripper_and_trained_load_are_unchanged(self):
        from integration.kitchen.vla.observation import corrected_width
        self.assertAlmostEqual(corrected_width(.0834, 0.), .0834)
        self.assertAlmostEqual(corrected_width(.0684, 4.), .0684)
        self.assertAlmostEqual(corrected_width(.0684, 1.5), .0684)

    def test_extra_indentation_is_added_back_at_the_measured_pad_stiffness(self):
        from integration.kitchen.vla.observation import corrected_width
        # Closed-loop slope 5.7 N/mm: at x3 the apple reads 67.4 mm at a ~10.8 N median load.
        self.assertAlmostEqual(corrected_width(.0674, 10.8), .0686, places=4)

    def test_pad_forces_sum_every_pad_on_the_arm(self):
        from integration.kitchen.vla.observation import pad_normal_forces
        contact = [SimpleNamespace(geom1=5, geom2=90), SimpleNamespace(geom1=7, geom2=91)]
        scene = SimpleNamespace(model=SimpleNamespace(), data=SimpleNamespace(ncon=2, contact=contact),
                                arms={'left': SimpleNamespace(pad_geoms=[5, 7]),
                                      'right': SimpleNamespace(pad_geoms=[9, 11])})
        forces = iter([np.array([3.5, 0, 0, 0, 0, 0]), np.array([2.5, 0, 0, 0, 0, 0])])
        with patch('mujoco.mj_contactForce', side_effect=lambda m, d, i, w: w.__setitem__(slice(None), next(forces))):
            result = pad_normal_forces(scene)
        self.assertAlmostEqual(result['left'], 6.0)
        self.assertEqual(result['right'], 0.)

    def test_flag_is_recorded_and_typed(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        with self.assertRaises(ValueError):
            PolicyEnvironment('missing.h5', state_gap_correction='yes')


class PromptOverrideTests(unittest.TestCase):
    def test_override_must_be_a_non_empty_string(self):
        from integration.kitchen.vla.environment import PolicyEnvironment
        with self.assertRaises(ValueError):
            PolicyEnvironment('missing.h5', prompt='   ')

    def test_default_prompt_is_the_episode_coarse_instruction(self):
        """An override is opt-in; without one the trained instruction is reproduced."""
        import inspect
        from integration.kitchen.vla.environment import PolicyEnvironment
        signature = inspect.signature(PolicyEnvironment.__init__)
        self.assertIsNone(signature.parameters['prompt'].default)
