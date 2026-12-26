"""Unit tests for P0 contractive funneling and widened research initialization."""
import math
import unittest

import mujoco
import numpy as np

from integration.kitchen.planning.expert import KitchenExpert
from integration.kitchen.planning.funnel import (
    funnel_rng,
    sample_basket_slot_offset,
    sample_tray_slot_offset,
)
from integration.kitchen.runtime.client import LocalPlannerClient
from robot_arm.kitchen import research_initialization as init
from robot_arm.kitchen.control import tcp_pose
from robot_arm.kitchen.model import build_scene
from robot_arm.kitchen.platform import KitchenPlatform

LAYOUT = "kitchen_v3_norice_candidate_013"


class P0FunnelingTests(unittest.TestCase):
    def test_research_initialization_randomizes_wood_tray_and_wider_fruit_yaw(self):
        scene = build_scene(layout_id=LAYOUT, seed=0)
        q0, v0 = scene.data.qpos.copy(), scene.data.qvel.copy()
        tray_xy, banana_yaws, apple_yaws = [], [], []
        for seed in range(10):
            scene.data.qpos[:] = q0
            scene.data.qvel[:] = v0
            mujoco.mj_forward(scene.model, scene.data)
            meta = init.initialize_research_scene(scene, seed)
            self.assertTrue(meta["geometry"]["pass"])
            self.assertIn("wood_tray", meta["randomized_objects"])
            t_adr, _ = init._free_address(scene, "wood_tray")
            tray_xy.append(scene.data.qpos[t_adr:t_adr + 2] - q0[t_adr:t_adr + 2])
            for name, bucket in (("banana", banana_yaws), ("apple", apple_yaws)):
                adr, _ = init._free_address(scene, name)
                w, x, y, z = scene.data.qpos[adr + 3:adr + 7]
                bucket.append(2. * math.atan2(z, w))
        tray_xy = np.asarray(tray_xy)
        self.assertTrue(np.all(np.abs(tray_xy) <= init.TRAY_XY_HALF_RANGE_M + 1e-12))
        self.assertGreater(float(np.ptp(tray_xy[:, 0])), .008)
        self.assertGreater(float(np.ptp(tray_xy[:, 1])), .006)
        self.assertGreater(float(np.max(np.abs(banana_yaws))), math.radians(5.))
        self.assertLessEqual(float(np.max(np.abs(banana_yaws))), init.GROUP_YAW_HALF_RANGE_RAD["banana"] + 1e-9)
        self.assertGreater(float(np.max(np.abs(apple_yaws))), math.radians(12.))
        self.assertLessEqual(float(np.max(np.abs(apple_yaws))), init.GROUP_YAW_HALF_RANGE_RAD["apple"] + 1e-9)

    def test_slot_samplers_stay_within_safe_basket_and_tray_bounds(self):
        rng = funnel_rng(42, "kitchen_expert_v3:D09:apple:hotdog", "slot_bounds")
        for _ in range(200):
            ba = sample_basket_slot_offset("apple", rng)
            bb = sample_basket_slot_offset("banana", rng)
            self.assertLessEqual(abs(ba[0]), .030 + 1e-12)
            self.assertLessEqual(abs(ba[1]), .024 + 1e-12)
            self.assertLessEqual(abs(bb[0]), .010 + 1e-12)
            self.assertGreaterEqual(bb[1], -1e-12)
            self.assertLessEqual(bb[1], .016 + 1e-12)

            ta = sample_tray_slot_offset("apple", rng)
            tb = sample_tray_slot_offset("banana", rng)
            tm = sample_tray_slot_offset("hotdog_container", rng)
            self.assertLessEqual(abs(tb[0]), .010 + 1e-12)
            self.assertLessEqual(abs(tb[1]), .008 + 1e-12)
            # Fruit stays strictly on left half (<-0.08m), meal strictly on right half (>+0.09m).
            self.assertLess(-.11 + ta[0], -.085)
            self.assertLess(-.11 + tb[0], -.090)
            self.assertGreater(.11 + tm[0], .095)

    def test_prepare_funnel_start_perturbs_research_profile_and_leaves_fixed_untouched(self):
        fixed_p = KitchenPlatform(layout=LAYOUT, seed=0, initialization_profile="fixed")
        try:
            fixed_expert = KitchenExpert(fixed_p, LocalPlannerClient(fixed_p))
            self.assertEqual(fixed_expert.funnel_profile, "none")
        finally:
            fixed_p.close()

        case = {"case_id": "kitchen_expert_v3:D09:apple:hotdog", "task": "D09", "fruit": "apple", "meal": "hotdog"}
        perturbed_count = 0
        canonical_count = 0
        left_tcps = []
        for seed in range(6):
            p = KitchenPlatform(layout=LAYOUT, seed=seed, initialization_profile="research")
            try:
                client = LocalPlannerClient(p)
                expert = KitchenExpert(p, client, motion_profile="standard")
                self.assertEqual(expert.funnel_profile, "p0")
                q_before = p.scene.data.qpos[list(p.scene.arms["left"].qpos)].copy()
                expert.prepare_funnel_start(case)
                q_after = p.scene.data.qpos[list(p.scene.arms["left"].qpos)].copy()
                tcp_l, _ = tcp_pose(p.scene.data, p.scene.arms["left"])
                left_tcps.append(tcp_l)
                if np.max(np.abs(q_after - q_before)) > .005:
                    perturbed_count += 1
                else:
                    canonical_count += 1
                self.assertFalse(p.controller.stopped)
            finally:
                p.close()
        self.assertGreaterEqual(perturbed_count, 3)
        self.assertGreater(float(np.linalg.norm(np.ptp(np.asarray(left_tcps), axis=0))), .030)

    def test_r2_preparation_heats_meal_so_green_lamp_matches_composite_markov_state(self):
        from integration.kitchen.tasks.catalog import known_cases
        case = next(c for c in known_cases("kitchen_expert_v3") if c["case_id"] == "kitchen_expert_v3:R2:burger")
        p = KitchenPlatform(layout=LAYOUT, seed=0, initialization_profile="research", record_physics=False)
        try:
            expert = KitchenExpert(p, LocalPlannerClient(p), motion_profile="faster", funnel_profile="none")
            expert.prepare(case)
            dev = p.controller.devices
            self.assertTrue(dev.meal_ready("burger_container"))
            self.assertIn("burger_container", dev.heated)
            self.assertGreaterEqual(dev.angle("microwave_hinge"), math.radians(90.))
        finally:
            p.close()


if __name__ == "__main__":
    unittest.main()
