"""Regression tests for posture-regularized IK, symmetric jaw selection, and closed-jaw return_home."""
import math
import unittest

import mujoco
import numpy as np

from integration.kitchen.planning.common import (
    DOWN,
    banana_tray_rotations,
    path_kinematic_cost,
    rz,
    solve_posture_ik,
)
from integration.kitchen.planning.expert import KitchenExpert
from integration.kitchen.planning.meal_geometry import plan_grasp
from integration.kitchen.runtime.client import LocalPlannerClient
from robot_arm.kitchen.control import tcp_pose
from robot_arm.kitchen.limits import joint_control_limits
from robot_arm.kitchen.platform import KitchenPlatform

LAYOUT = "kitchen_v3_norice_candidate_013"


class PlannerPostureOptimizationTests(unittest.TestCase):
    def test_banana_tray_rotations_prefers_smaller_turn_angle(self):
        tray = np.eye(3)
        near_pos_y = rz(math.radians(78.))
        ordered = banana_tray_rotations(near_pos_y, tray)
        self.assertEqual(len(ordered), 2)
        # First candidate must point along +Y (+90 deg, only 12 deg away), not -Y (-90 deg, 168 deg away).
        np.testing.assert_allclose(ordered[0][:, 0], [0., 1., 0.], atol=1e-12)
        np.testing.assert_allclose(ordered[1][:, 0], [0., -1., 0.], atol=1e-12)

    def test_solve_posture_ik_meets_pose_tolerance_with_safe_joint_margin(self):
        p = KitchenPlatform(layout=LAYOUT, seed=1, initialization_profile="research")
        try:
            arm = p.scene.arms["left"]
            lo, hi = joint_control_limits(p.scene.model, arm)
            target_pos = np.array([-.55, -.32, .92])
            target_rot = rz(math.pi / 2) @ DOWN
            res = solve_posture_ik(
                p.scene, "left", target_pos, target_rot,
                max_iterations=400, position_tolerance=.0005, rotation_tolerance=.004,
            )
            self.assertTrue(res.success)
            self.assertLess(res.position_error, .0005)
            self.assertLess(res.rotation_error, .004)
            from robot_arm.kitchen.control import solve_ik
            raw = solve_ik(
                p.scene, "left", target_pos, target_rot,
                max_iterations=400, position_tolerance=.0005, rotation_tolerance=.004,
            )
            raw_margins = np.minimum(raw.q - lo, hi - raw.q)
            margins = np.minimum(res.q - lo, hi - res.q)
            self.assertGreater(float(margins.min()), .10)
            self.assertGreater(float(margins.min()), float(raw_margins.min()))
            cost, min_m, _, _ = path_kinematic_cost([p.scene.data.qpos[list(arm.qpos)], res.q], lo, hi)
            self.assertGreater(min_m, .10)
            self.assertTrue(math.isfinite(cost))
        finally:
            p.close()

    def test_meal_grasp_selects_near_wrist_roll_without_limit_slam(self):
        for seed in (0, 1, 2):
            p = KitchenPlatform(layout=LAYOUT, seed=seed, initialization_profile="research")
            try:
                arm = p.scene.arms["right"]
                lo, hi = joint_control_limits(p.scene.model, arm)
                q7_start = float(p.scene.data.qpos[list(arm.qpos)][6])
                for meal in ("burger_container", "hotdog_container"):
                    grasp = plan_grasp(p.scene, meal, plan_approach=True, destination="tray")
                    q_end = np.asarray(grasp.approach_joints[-1])
                    # Must not spin > 135 deg or slam q7 into +-2.6895 limit when 180-deg symmetric jaw roll exists.
                    self.assertLess(abs(float(q_end[6]) - q7_start), 2.1)
                    margins = np.minimum(q_end - lo, hi - q_end)
                    self.assertGreater(float(margins.min()), .10)
            finally:
                p.close()

    def test_closed_empty_jaws_return_home_does_not_false_collide_into_wrist_flip(self):
        p = KitchenPlatform(layout=LAYOUT, seed=0, initialization_profile="research")
        try:
            m, d = p.scene.model, p.scene.data
            adr = m.jnt_qposadr[m.joint("microwave_hinge").id]
            d.qpos[adr] = 0.
            mujoco.mj_forward(m, d)
            expert = KitchenExpert(p, LocalPlannerClient(p), motion_profile="faster")
            expert.set_empty_jaws(.05)
            q5_peaks = []
            p.post_step_observers.append(
                lambda ctrl: q5_peaks.append(abs(float(ctrl.scene.data.qpos[list(ctrl.scene.arms["right"].qpos)][4])))
            )
            expert.return_home("right")
            # Direct joint-space home from home pose with closed jaws must keep R_q5 near 0 (never +2.42 rad thrash).
            self.assertLess(max(q5_peaks, default=0.), .15)
        finally:
            p.close()

    def test_outward_bezier_carry_always_bows_away_from_shoulder_y_zero(self):
        from integration.kitchen.planning.curved_motion import bezier_positions
        # Both counter->basket (+Y travel) and basket->tray (-Y travel) with y_bow<0 must bow toward -Y.
        pos_to_basket, _ = bezier_positions([-.52, -.35, .90], [-.52, .06, .95], .12, "carry", bend=.7, y_bow=-.06)
        pos_to_tray, _ = bezier_positions([-.52, .06, .95], [-.11, -.38, .92], .12, "carry", bend=.7, y_bow=-.06)
        # Early control tangent on counter->basket must deflect toward -Y (< start_y = -0.35), never +Y into y=0.
        self.assertLess(float(pos_to_basket[2, 1]), -.35)
        self.assertLess(float(pos_to_tray.min(axis=0)[1]), -.38)


if __name__ == "__main__":
    unittest.main()
