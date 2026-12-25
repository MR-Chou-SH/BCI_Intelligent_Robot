"""Shared expert constants and bounded reference-call helpers."""
from __future__ import annotations
import json
import math

import mujoco
import numpy as np

from robot_arm.kitchen.control import IKResult, solve_ik, tcp_pose
from robot_arm.kitchen.limits import joint_control_limits
from integration.kitchen.planning.reference_trajectories import ASSETS, inspect

NEUTRAL_POSTURE = np.array([0., -.25, 0., -1.75, 0., 2.00, 0.])


def rz(angle):
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, -s, 0.], [s, c, 0.], [0., 0., 1.]])


def banana_tray_rotations(body_rotation,tray_frame):
    """Align the long X axis with tray Y, retaining the fruit's up/down face.

    Orders the two valid +/-tray_Y alignments by smallest 3D rotation from ``body_rotation``.
    """
    up=1. if body_rotation[:,2]@tray_frame[:,2]>=0 else -1.
    candidates=[tray_frame@rz(angle)@np.diag([1.,up,up])
                for angle in (-up*math.pi/2,up*math.pi/2)]
    candidates.sort(key=lambda desired:-float(np.trace(np.asarray(body_rotation).T@desired)))
    return candidates


def solve_posture_ik(scene, side, position, rotation=None, max_iterations=400, scratch_data=None,
                     position_tolerance=.002, rotation_tolerance=.03, limit_buffer=.38,
                     limit_gain=.16):
    """6-DoF DLS IK with 1-D null-space joint-limit barrier repulsion.

    Operates strictly in the planner on detached data; when all joints sit outside
    ``limit_buffer``, reduces identically to minimum-norm DLS ``solve_ik``.
    """
    m, live = scene.model, scene.data
    a = scene.arms[side]
    pos = np.asarray(position, dtype=float)
    scratch = mujoco.MjData(m) if scratch_data is None else scratch_data
    scratch.qpos[:] = live.qpos
    scratch.qvel[:] = 0
    mujoco.mj_kinematics(m, scratch); mujoco.mj_comPos(m, scratch)
    _, cur_rot = tcp_pose(scratch, a)
    rot = cur_rot if rotation is None else np.asarray(rotation, dtype=float)
    q = scratch.qpos[list(a.qpos)].copy()
    lower, upper = joint_control_limits(m, a)
    eye6 = (.03 ** 2) * np.eye(6)
    eye6_null = 1e-7 * np.eye(6)
    pe = re = float("inf")
    for it in range(max_iterations):
        scratch.qpos[list(a.qpos)] = q
        mujoco.mj_kinematics(m, scratch); mujoco.mj_comPos(m, scratch)
        cur, cur_rot = tcp_pose(scratch, a)
        p_err = pos - cur
        quat = np.empty(4)
        mujoco.mju_mat2Quat(quat, (rot @ cur_rot.T).ravel())
        if quat[0] < 0:
            quat *= -1
        r_err = np.empty(3)
        mujoco.mju_quat2Vel(r_err, quat, 1.)
        pe, re = float(np.linalg.norm(p_err)), float(np.linalg.norm(r_err))
        min_m = float(np.minimum(q - lower, upper - q).min())
        if pe < position_tolerance and re < rotation_tolerance and (it >= 8 or min_m >= limit_buffer):
            return IKResult(q, pe, re, True)
        jacp = np.zeros((3, m.nv)); jacr = np.zeros((3, m.nv))
        mujoco.mj_jac(m, scratch, jacp, jacr, cur, a.tcp_body)
        jac = np.vstack([jacp[:, list(a.dofs)], .3 * jacr[:, list(a.dofs)]])
        err = np.concatenate([p_err, .3 * r_err])
        jjt = jac @ jac.T
        dq_task = jac.T @ np.linalg.solve(jjt + eye6, err)
        d_lo = q - lower
        d_hi = upper - q
        if float(min(d_lo.min(), d_hi.min())) < limit_buffer:
            g_lim = np.zeros(7)
            m_lo = d_lo < limit_buffer
            m_hi = d_hi < limit_buffer
            g_lim[m_lo] += ((limit_buffer - d_lo[m_lo]) / limit_buffer) ** 2
            g_lim[m_hi] -= ((limit_buffer - d_hi[m_hi]) / limit_buffer) ** 2
            g = limit_gain * g_lim
            dq_null = g - jac.T @ np.linalg.solve(jjt + eye6_null, jac @ g)
        else:
            dq_null = 0.
        dq = np.clip(dq_task + dq_null, -.12, .12)
        q = np.clip(q + dq, lower, upper)
    if pe < position_tolerance and re < rotation_tolerance:
        return IKResult(q, pe, re, True)
    return solve_ik(scene, side, pos, rot, max_iterations=max_iterations,
                    position_tolerance=position_tolerance, rotation_tolerance=rotation_tolerance)


def path_kinematic_cost(path, lower, upper):
    """Score a 7-DoF joint waypoint sequence by joint travel, limit margin, and max single-joint span."""
    Q = np.asarray(path, dtype=float)
    if Q.ndim == 1:
        Q = Q[None, :]
    margins = np.minimum(Q - np.asarray(lower)[None, :], np.asarray(upper)[None, :] - Q)
    min_margin = float(margins.min())
    if len(Q) > 1:
        dq = np.abs(np.diff(Q, axis=0))
        path_len = float(dq.sum())
        max_span = float((Q.max(axis=0) - Q.min(axis=0)).max())
    else:
        path_len = 0.
        max_span = 0.
    limit_pen = 75. * max(0., .24 - min_margin) ** 2
    if min_margin < .10:
        limit_pen += 60. * (.10 - min_margin) / .10
    if min_margin < .03:
        limit_pen += 220.
    span_pen = 5. * max(0., max_span - 1.40) ** 2
    return path_len + limit_pen + span_pen, min_margin, path_len, max_span


def reference_calls_between(start,end):
    """Closed control-frame window, including a clipped last RPC batch."""
    if start%20 or end%20 or end<=start:raise ValueError("REFERENCE_CONTROL_FRAME_WINDOW")
    inspect(ASSETS)
    selected=[]
    for line in (ASSETS/"burger_public_calls.jsonl").read_text().splitlines():
        row=json.loads(line);tick=row["start_tick"]
        if row["method"] in ("reset","hold"):continue
        if not (start<=tick<end or tick==end and row["method"]=="end_contact"):continue
        if row["method"]=="execute_trajectory":
            row["args"]["waypoints"]=row["args"]["waypoints"][:(end-tick)//20]
        elif row["method"]=="step":
            row["args"]["n_substeps"]=min(row["args"]["n_substeps"],end-tick)
            row["end_tick"]=min(row["end_tick"],end)
        selected.append(row)
    return selected


class ExpertFailure(RuntimeError):
    pass



DOWN = np.array([[0., -1., 0.], [-1., 0., 0.], [0., 0., -1.]])
ENABLE_ELBOW_DOOR_CHECK = False
