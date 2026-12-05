"""Policy execution must reproduce the limits the demonstration was recorded under."""
import unittest

from integration.kitchen.vla.motion_limits import DEVICE_GEOMS, apply, filter_violations, source_scale


def contact(force, limit=15.):
    return {'geom1': 'left_fr3_link7', 'geom2': 'v3_counter_top', 'normal_force_n': force,
            'limit_n': limit, 'distance_m': -0.001}


class SourceScaleTests(unittest.TestCase):
    def test_collection_modes_map_to_their_execution_limits(self):
        self.assertEqual(source_scale({'direct_fast': {'time_compression': 4.},
                                       'postprocessing': {'status': 'DIRECT_FAST',
                                                          'settings': {'mode': 'adaptive'}}}), 4.)
        self.assertEqual(source_scale({'postprocessing': {'status': 'OPTIMIZED',
                                                          'settings': {'mode': 'adaptive'}}}), 4.)
        # An adaptive batch that fell back to the native 1x backup is ordinary data.
        self.assertEqual(source_scale({'postprocessing': {'status': 'ORIGINAL_FALLBACK',
                                                          'settings': {'mode': 'adaptive'}}}), 1.)
        self.assertEqual(source_scale({'postprocessing': {'status': 'OPTIMIZED',
                                                          'settings': {'mode': 'continuous'}}}), 1.)
        self.assertEqual(source_scale({}), 1.)

    def test_untrusted_compression_values_fall_back_to_ordinary_limits(self):
        self.assertEqual(source_scale({'direct_fast': {'time_compression': 99.},
                                       'postprocessing': {'status': 'DIRECT_FAST'}}), 1.)


class GuardFilterTests(unittest.TestCase):
    def limits(self, scale):
        from integration.kitchen.data.speed_stress import relax
        from robot_arm.kitchen.control import DualArmController

        class Controller:
            velocity_limit = DualArmController.velocity_limit
            tcp_command_velocity = DualArmController.tcp_command_velocity
            tcp_velocity_limit = DualArmController.tcp_velocity_limit
            reference = None

            def prepare_joint_targets(self, values, reference=None):
                return values

        return relax(Controller(), scale)

    def test_default_scale_keeps_the_guard_exactly_as_before(self):
        limits = self.limits(1.)
        violations = [contact(20.), contact(50., 40.), {'kind': 'tcp_speed', 'speed_m_s': .3}]
        self.assertEqual(filter_violations(violations, limits), violations)

    def test_relaxed_scale_only_drops_contacts_the_data_can_reach(self):
        limits = self.limits(4.)
        ordinary = contact(28.)
        intentional = contact(50., 40.)
        beyond = contact(70.)
        tcp = {'kind': 'tcp_speed', 'speed_m_s': .3}
        self.assertEqual(filter_violations([ordinary, intentional], limits), [])
        self.assertEqual(filter_violations([beyond], limits),
                         [{**beyond, 'original_limit_n': 15., 'limit_n': 60.}])
        # A 0.3 m/s measured TCP speed is normal for 4x data, not a violation.
        self.assertEqual(filter_violations([tcp], limits), [])


class ControllerRelaxTests(unittest.TestCase):
    def test_apply_relaxes_one_private_controller_and_jaw_step(self):
        from robot_arm.kitchen.platform import KitchenPlatform
        platform = KitchenPlatform(layout='kitchen_v3_norice_candidate_013', seed=0)
        try:
            controller = platform.controller
            limits = apply(controller, 4.)
            self.assertAlmostEqual(controller.velocity_limit, 2.8)
            self.assertAlmostEqual(controller.tcp_command_velocity, .48)
            self.assertAlmostEqual(limits['jaw_tendon_m_per_frame'], .008)
            self.assertEqual(len(controller.contact_guard.device_contacts), len(DEVICE_GEOMS))
            goal = controller.reference.copy()
            goal[7] = controller.reference[7] + .05
            accepted = controller.accept_joint_targets(goal)
            self.assertAlmostEqual(accepted[7] - controller.reference[7], .008)
        finally:
            platform.close()

    def test_default_scale_keeps_the_original_limits(self):
        from robot_arm.kitchen.platform import KitchenPlatform
        platform = KitchenPlatform(layout='kitchen_v3_norice_candidate_013', seed=0)
        try:
            controller = platform.controller
            apply(controller, 1.)
            self.assertAlmostEqual(controller.velocity_limit, .7)
            self.assertEqual(len(controller.contact_guard.device_contacts), 0)
        finally:
            platform.close()


class RolloutArgumentTests(unittest.TestCase):
    def test_rollout_accepts_auto_and_numeric_scales(self):
        from unittest.mock import patch
        from integration.kitchen.vla import rollout
        for value, expected in (('auto', None), ('4', 4.), ('4.0', 4.), ('1', 1.)):
            with patch.object(rollout, 'run', return_value={'task_success': False}) as called, \
                 patch('sys.argv', ['rollout', '--trajectory', 'x', '--output', '/tmp/y',
                                    '--motion-scale', value]):
                self.assertEqual(rollout.main(), 1)
            self.assertEqual(called.call_args.kwargs['motion_scale'], expected)

    def test_rollout_rejects_out_of_range_scale(self):
        from unittest.mock import patch
        from integration.kitchen.vla import rollout
        for value in ('0', '5', 'abc'):
            with patch.object(rollout, 'run'), \
                 patch('sys.argv', ['rollout', '--trajectory', 'x', '--output', '/tmp/y',
                                    '--motion-scale', value]):
                with self.assertRaises(SystemExit):
                    rollout.main()


if __name__ == '__main__':
    unittest.main()
