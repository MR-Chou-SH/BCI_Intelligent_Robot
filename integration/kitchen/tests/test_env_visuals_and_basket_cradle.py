"""Tests for anti-roll wash basket cradle, procedural fruit textures, and 3-state device visuals."""
import math
import unittest

import mujoco
import numpy as np

from integration.kitchen.vla.images import Camera, CameraRig
from robot_arm.kitchen.contact_v4 import BASKET_SUPPORT_GEOMS
from robot_arm.kitchen.device_visuals import DEVICE_VISUALS_VERSION, add_device_visuals
from robot_arm.kitchen.devices import DeviceState
from robot_arm.kitchen.fruit_textures import FRUIT_GEOM_MATERIALS
from robot_arm.kitchen.model import build_scene

LAYOUT = "kitchen_v3_norice_candidate_013"


class BasketCradleAndVisualsTests(unittest.TestCase):
    def test_basket_cradle_geoms_use_condim6_and_arrest_tilted_rolling_apple(self):
        scene = build_scene(layout_id=LAYOUT, seed=0)
        m, d = scene.model, scene.data
        for name in BASKET_SUPPORT_GEOMS:
            gid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_GEOM, name)
            self.assertGreaterEqual(gid, 0, name)
            self.assertEqual(int(m.geom_condim[gid]), 6, name)
            self.assertEqual(int(m.geom_priority[gid]), 1, name)
            self.assertGreaterEqual(float(m.geom_friction[gid, 2]), .05, name)

        # Drop a 30-deg tilted apple 2 cm above the basket with 0.25 m/s horizontal speed.
        basket_pos = d.xpos[m.body("basket").id].copy()
        jnt = m.joint("apple_free").id
        qadr, dadr = int(m.jnt_qposadr[jnt]), int(m.jnt_dofadr[jnt])
        tilt = math.radians(30.)
        d.qpos[qadr:qadr + 7] = [
            basket_pos[0] + .012, basket_pos[1] + .010, basket_pos[2] + .062,
            math.cos(tilt / 2), math.sin(tilt / 2), 0., 0.,
        ]
        d.qvel[dadr:dadr + 6] = [.22, .18, 0., 0., 4.0, 0.]
        mujoco.mj_forward(m, d)
        mujoco.mj_step(m, d, nstep=750)
        settled = d.xpos[m.body("apple").id] - basket_pos
        radial_offset = float(np.linalg.norm(settled[:2]))
        self.assertLess(radial_offset, .040, f"Apple rolled too far from basket center: {settled}")
        self.assertTrue(DeviceState(scene).in_basket("apple"))

    def test_tray_bottom_uses_condim6_and_arrests_rolling_apple_inside_rim(self):
        scene = build_scene(layout_id=LAYOUT, seed=0)
        m, d = scene.model, scene.data
        gid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_GEOM, "tray_bottom")
        self.assertGreaterEqual(gid, 0)
        self.assertEqual(int(m.geom_condim[gid]), 6)
        self.assertEqual(int(m.geom_priority[gid]), 1)
        self.assertGreaterEqual(float(m.geom_friction[gid, 2]), .05)

        # Place apple at left-half tray slot with horizontal velocity & spin (mimicking tray start/stop jerk).
        tray_id = m.body("wood_tray").id
        tray_pos = d.xpos[tray_id].copy()
        jnt = m.joint("apple_free").id
        qadr, dadr = int(m.jnt_qposadr[jnt]), int(m.jnt_dofadr[jnt])
        d.qpos[qadr:qadr + 7] = [tray_pos[0] - .11, tray_pos[1], tray_pos[2] + .044, 1., 0., 0., 0.]
        d.qvel[dadr:dadr + 6] = [-.24, .18, 0., 0., -3.5, 0.]
        mujoco.mj_forward(m, d)
        mujoco.mj_step(m, d, nstep=600)
        from robot_arm.kitchen.registry import object_bounds
        lo, hi = object_bounds(scene, "apple", frame_body="wood_tray")
        self.assertTrue(np.all(lo[:2] >= [-.233, -.153]), f"Apple rolled past tray min rim: {lo[:2]}")
        self.assertTrue(np.all(hi[:2] <= [.233, .153]), f"Apple rolled past tray max rim: {hi[:2]}")

    def test_fruit_procedural_textures_and_three_state_device_visuals(self):
        scene = build_scene(layout_id=LAYOUT, seed=0)
        m, d = scene.model, scene.data
        self.assertEqual(DEVICE_VISUALS_VERSION, "kitchen_device_visuals_v3")

        # Verify every fruit geom binds unwashed matte cubemap by default and has a washed glossy counterpart.
        for gname, (unwashed_mat, washed_mat) in FRUIT_GEOM_MATERIALS.items():
            gid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_GEOM, gname)
            u_mid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_MATERIAL, unwashed_mat)
            w_mid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_MATERIAL, washed_mat)
            self.assertGreaterEqual(gid, 0, gname)
            self.assertEqual(int(m.geom_matid[gid]), u_mid, gname)
            self.assertGreaterEqual(w_mid, 0, washed_mat)
            self.assertLessEqual(float(m.mat_specular[u_mid]), .10)
            self.assertGreaterEqual(float(m.mat_specular[w_mid]), .80)
            u_tid = int(m.mat_texid[u_mid, mujoco.mjtTextureRole.mjTEXROLE_RGB])
            w_tid = int(m.mat_texid[w_mid, mujoco.mjtTextureRole.mjTEXROLE_RGB])
            self.assertGreaterEqual(u_tid, 0)
            self.assertGreaterEqual(w_tid, 0)
            self.assertNotEqual(u_tid, w_tid)

        rig = CameraRig(scene)
        main_cam = Camera(scene, {"camera": "v3_main55", "width": 640, "height": 360, "zoom": 1., "lookat": None})
        try:
            idle = rig.render(device_state={"heating": None, "heated": [], "cleaned": []})
            heating = rig.render(device_state={"heating": "burger_container", "heated": [], "cleaned": []})
            heated = rig.render(device_state={"heating": None, "heated": ["burger_container"], "cleaned": []})
            self.assertFalse(np.array_equal(idle, heating))
            self.assertFalse(np.array_equal(idle, heated))
            self.assertFalse(np.array_equal(heating, heated))
            diff_heat = heated.astype(int) - idle.astype(int)
            changed = np.abs(diff_heat).sum(axis=-1) > 40
            self.assertTrue(np.any(changed))
            self.assertGreater(diff_heat[changed, 1].mean(), diff_heat[changed, 0].mean() + 40)

            # Turn water on and verify wash amber -> wash green + clean fruit texture swap.
            sw = m.jnt_qposadr[m.joint("faucet_switch").id]
            d.qpos[sw] = math.radians(55.)
            mujoco.mj_forward(m, d)
            washing = main_cam.render(device_state={"heating": None, "heated": [], "cleaned": []})
            washed = main_cam.render(device_state={"heating": None, "heated": [], "cleaned": ["apple", "banana"]})
            self.assertFalse(np.array_equal(washing, washed))
            diff_wash = washed.astype(int) - washing.astype(int)
            wash_changed = np.abs(diff_wash).sum(axis=-1) > 25
            self.assertGreater(int(wash_changed.sum()), 80)

            # Verify close-up apple & banana texture swap increases vibrancy/brightness when washed.
            close_cam = mujoco.MjvCamera()
            mujoco.mjv_defaultCamera(close_cam)
            close_cam.lookat[:] = [-0.84, -0.25, 0.83]
            close_cam.distance = 0.35
            close_cam.azimuth = 90.
            close_cam.elevation = -30.
            with mujoco.Renderer(m, height=256, width=256) as r:
                r.update_scene(d, camera=close_cam)
                add_device_visuals(r.scene, m, d, {"cleaned": []})
                raw_fruits = r.render().copy()
                r.update_scene(d, camera=close_cam)
                add_device_visuals(r.scene, m, d, {"cleaned": ["apple", "banana"]})
                clean_fruits = r.render().copy()
            fruit_diff = np.abs(clean_fruits.astype(int) - raw_fruits.astype(int)).sum(axis=-1) > 25
            self.assertGreater(int(fruit_diff.sum()), 400)
            self.assertGreater(clean_fruits[fruit_diff].mean(), raw_fruits[fruit_diff].mean() + 8.)
        finally:
            main_cam.close()
            rig.close()


if __name__ == "__main__":
    unittest.main()
