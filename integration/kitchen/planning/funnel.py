"""Deterministic seed-bound P0 contractive funneling helpers for Kitchen V3 experts.

Widens the visited state distribution (perturbed arm starts, stage-transition
parking poses, offset pre-approach waypoints, and basket/tray placement slots)
while keeping every converging motion smooth, unimodal, collision-checked, and
on the same IK branch.
"""
from __future__ import annotations

import hashlib
import math

import mujoco
import numpy as np

from robot_arm.kitchen.control import solve_ik, tcp_pose
from robot_arm.kitchen.limits import joint_control_limits
from integration.kitchen.planning.common import rz, solve_posture_ik

FUNNEL_PROFILES = ("none", "p0")
FUNNEL_SCHEMA = "kitchen_p0_funnel_v1"


def rx(angle: float) -> np.ndarray:
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[1., 0., 0.], [0., c, -s], [0., s, c]])


def ry(angle: float) -> np.ndarray:
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, 0., s], [0., 1., 0.], [-s, 0., c]])


def funnel_rng(seed: int, case_id: str, tag: str) -> np.random.Generator:
    """Independent deterministic PCG64 stream per (seed, case_id, tag)."""
    digest = hashlib.sha256(f"{FUNNEL_SCHEMA}:{int(seed)}:{case_id}:{tag}".encode()).digest()
    return np.random.Generator(np.random.PCG64(int.from_bytes(digest[:8], "little")))


def sample_start_arm_q(expert, side: str, rng: np.random.Generator, *,
                       xy_m: float = .045, z_lo: float = -.030, z_hi: float = .045,
                       yaw_deg: float = 10., tilt_deg: float = 5.,
                       max_joint_delta: float = .32, min_clearance_m: float = .015):
    """Sample a collision-checked start arm pose near current home pose on the same IK branch."""
    view = expert.view()
    arm = view.arms[side]
    q_ref = view.data.qpos[list(arm.qpos)].copy()
    tcp0, rot0 = tcp_pose(view.data, arm)
    lower, upper = joint_control_limits(view.model, arm)
    geometry = expert.platform.geometry
    q_full0 = view.data.qpos.copy()

    for _ in range(16):
        offset = np.array([
            float(rng.uniform(-xy_m, xy_m)),
            float(rng.uniform(-xy_m, xy_m)),
            float(rng.uniform(z_lo, z_hi)),
        ])
        d_rot = (rz(math.radians(float(rng.uniform(-yaw_deg, yaw_deg))))
                 @ ry(math.radians(float(rng.uniform(-tilt_deg, tilt_deg))))
                 @ rx(math.radians(float(rng.uniform(-tilt_deg, tilt_deg)))))
        res = solve_posture_ik(view, side, tcp0 + offset, rot0 @ d_rot, max_iterations=350,
                               position_tolerance=.001, rotation_tolerance=.01)
        if not res.success:
            continue
        q_cand = np.asarray(res.q, dtype=float)
        if np.any(q_cand < lower + .08) or np.any(q_cand > upper - .08):
            continue
        if float(np.max(np.abs(q_cand - q_ref))) > max_joint_delta:
            continue
        q_full1 = q_full0.copy()
        q_full1[list(arm.qpos)] = q_cand
        if not geometry.certificate(q_full0, q_full1, margin=min_clearance_m)["pass"]:
            continue
        if not expert.door_path_clear(side, q_cand):
            continue
        return q_cand, offset.tolist()
    return None, None


def sample_pre_approach_pose(expert, side: str, anchor_pos: np.ndarray, anchor_rot: np.ndarray,
                             rng: np.random.Generator, *,
                             local_ranges: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
                             yaw_deg: float = 6., tilt_deg: float = 4.,
                             max_branch_delta: float = .55, min_clearance_m: float = .003,
                             target_q: np.ndarray | None = None):
    """Sample a collision-checked perturbed pre-approach pose that funnels smoothly into anchor.

    local_ranges are ((x_lo, x_hi), (y_lo, y_hi), (z_lo, z_hi)) expressed in anchor_rot frame.
    Returns (leg1, pos_pre, rot_pre, local_offset) or None if no safe perturbation exists.
    """
    from .meal_geometry import MealGrasp, approach_path

    view = expert.view()
    arm = view.arms[side]
    lower, upper = joint_control_limits(view.model, arm)
    geometry = expert.platform.geometry
    # Exclude opposing finger-pad self-contact (present when empty jaws are closed for button press).
    finger_bodies = {int(view.model.geom_bodyid[g]) for g in arm.pad_geoms}
    pads = {g for g in geometry.active if int(view.model.geom_bodyid[g]) in finger_bodies}
    pairs = np.asarray([p for p in geometry.pairs()
                        if not all(int(g) in pads for g in p)], dtype=int)

    if target_q is None:
        anchor_ik = solve_posture_ik(view, side, np.asarray(anchor_pos), np.asarray(anchor_rot),
                                     max_iterations=400, position_tolerance=.0015, rotation_tolerance=.01)
        if not anchor_ik.success:
            return None
        q_anchor = np.asarray(anchor_ik.q, dtype=float)
    else:
        q_anchor = np.asarray(target_q, dtype=float)

    base_q = view.data.qpos.copy()

    for _ in range(12):
        local_off = np.array([
            float(rng.uniform(*local_ranges[0])),
            float(rng.uniform(*local_ranges[1])),
            float(rng.uniform(*local_ranges[2])),
        ])
        d_rot = (rz(math.radians(float(rng.uniform(-yaw_deg, yaw_deg))))
                 @ ry(math.radians(float(rng.uniform(-tilt_deg, tilt_deg))))
                 @ rx(math.radians(float(rng.uniform(-tilt_deg, tilt_deg)))))
        pos_pre = np.asarray(anchor_pos, dtype=float) + np.asarray(anchor_rot, dtype=float) @ local_off
        rot_pre = np.asarray(anchor_rot, dtype=float) @ d_rot

        # First verify leg 1 from current pose to pos_pre via collision-checked approach_path.
        goal = MealGrasp("funnel_pre", pos_pre, rot_pre, pos_pre, np.empty(7), 0.)
        try:
            leg1 = approach_path(view, goal, side)
        except ValueError:
            continue
        q_end1 = np.asarray(leg1[-1], dtype=float)
        if np.any(q_end1 < lower + .08) or np.any(q_end1 > upper - .08):
            continue

        # Verify leg 2 (q_end1 -> anchor) stays on the same IK branch and is collision-free.
        if target_q is None:
            scratch = expert.view()
            scratch.data.qpos[list(arm.qpos)] = q_end1
            mujoco.mj_forward(scratch.model, scratch.data)
            r_anc = solve_posture_ik(scratch, side, np.asarray(anchor_pos), np.asarray(anchor_rot),
                                     max_iterations=350, position_tolerance=.001, rotation_tolerance=.008)
            if not r_anc.success:
                continue
            q_leg2_end = np.asarray(r_anc.q, dtype=float)
            if float(np.max(np.abs(q_leg2_end - q_end1))) > max_branch_delta:
                continue
        else:
            q_leg2_end = q_anchor
            if float(np.max(np.abs(q_leg2_end - q_end1))) > 1.25:
                continue

        q_full_end1 = base_q.copy()
        q_full_end1[list(arm.qpos)] = q_end1
        q_full_end2 = base_q.copy()
        q_full_end2[list(arm.qpos)] = q_leg2_end
        if not geometry.certificate(q_full_end1, q_full_end2, pairs=pairs, margin=min_clearance_m)["pass"]:
            continue
        if not expert.door_path_clear(side, q_end1):
            continue
        return leg1, pos_pre, rot_pre, local_off.tolist()
    return None


def sample_basket_slot_offset(fruit: str, rng: np.random.Generator) -> np.ndarray:
    """Safe XY offset inside the anti-roll wash basket dish (keeps UMI jaws clear of groove ramps)."""
    if fruit == "banana":
        # Keep dy >= 0 after banana's -40 mm regrasp inset so its tip never climbs basket_groove_front.
        return np.array([float(rng.uniform(-.010, .010)), float(rng.uniform(.0, .016))])
    return np.array([float(rng.uniform(-.030, .030)), float(rng.uniform(-.024, .022))])


def sample_tray_slot_offset(name: str, rng: np.random.Generator) -> np.ndarray:
    """Safe tray-local XY offset preserving left-fruit / right-meal partition and rim clearance."""
    if name == "banana":
        return np.array([float(rng.uniform(-.010, .010)), float(rng.uniform(-.008, .008))])
    if name.endswith("_container"):
        return np.array([float(rng.uniform(-.012, .016)), float(rng.uniform(-.022, .022))])
    return np.array([float(rng.uniform(-.012, .018)), float(rng.uniform(-.016, .016))])
