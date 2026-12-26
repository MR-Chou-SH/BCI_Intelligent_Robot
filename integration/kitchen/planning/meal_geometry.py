"""Small measured-handle planner; no recorded poses or runtime attachments.

Candidates follow the compiled handle frame, including its tilt. Planning only
uses detached MuJoCo data. Endpoint clearance is not a dynamic grasp proof.
"""
from dataclasses import dataclass, field, replace
import math

import mujoco
import numpy as np

from robot_arm.kitchen.control import solve_ik, tcp_pose
from robot_arm.kitchen.collision import CollisionGeometry
from robot_arm.kitchen.limits import joint_control_limits
from robot_arm.kitchen.model import HOME
from robot_arm.kitchen.payload_geometry import CarriedGeometry
from robot_arm.kitchen.registry import geometry_bounds, object_bounds
from .common import path_kinematic_cost, solve_posture_ik


def handle_frames(scene, name):
    """Query both compiled bars, in world coordinates at the supplied state."""
    if name not in ("burger_container", "hotdog_container"):
        raise ValueError("MEAL_CARRIER_REQUIRED")
    meal = name.removesuffix("_container")
    return [{"geom_name": meal + "_grasp_" + side,
             "position_world_m": scene.data.geom_xpos[scene.model.geom(meal + "_grasp_" + side).id].tolist(),
             "rotation_world": scene.data.geom_xmat[scene.model.geom(meal + "_grasp_" + side).id].reshape(3, 3).tolist(),
             "half_size_m": scene.model.geom_size[scene.model.geom(meal + "_grasp_" + side).id].tolist()}
            for side in ("left", "right")]


def grasp_candidates(scene, name, *, pitches=(0., -15., -30., 15.), yaws=(0., -25., 25., -45., 45.)):
    """Pinch the bar's thin axis, approach along its outboard tangent.

    Bounded pitch alternatives and both jaw rolls cover IK alternatives;
    the object's measured translation, yaw and bar tilt are never hard-coded.
    """
    for frame in handle_frames(scene, name):
        bar = np.asarray(frame["rotation_world"])
        sign = 1. if frame["geom_name"].endswith("left") else -1.
        for pitch in pitches:
            t = math.radians(pitch)
            for yaw in yaws:
                a = math.radians(yaw)
                tangent = sign * (bar[:, 0] * math.cos(a) + bar[:, 1] * math.sin(a))
                z = tangent * math.cos(t) + bar[:, 2] * math.sin(t)
                for roll in (-1., 1.):
                    x = roll * (bar[:, 2] - np.dot(bar[:, 2], z) * z)
                    x /= np.linalg.norm(x)
                    rotation = np.column_stack((x, np.cross(z, x), z))
                    point = np.asarray(frame["position_world_m"]) - z * .006
                    yield frame, point, rotation


@dataclass
class MealGrasp:
    handle: str
    point: np.ndarray
    rotation: np.ndarray
    pre: np.ndarray
    pre_joints: np.ndarray
    clearance_m: float
    approach_joints: list = field(default_factory=list)


def _oven_destination_reachable(scene, view, data, arm, side, name, point, rotation):
    """Screen microwave mouth + cavity insertion reachability before picking a wrist pose."""
    oven_id = scene.model.body("microwave").id
    oven_rot = scene.data.xmat[oven_id].reshape(3, 3)
    body_id = scene.objects[name]
    body_rot = scene.data.xmat[body_id].reshape(3, 3)
    root = scene.data.xpos[body_id]
    delta_r = oven_rot @ body_rot.T
    rot_oven = delta_r @ rotation
    offset_oven = delta_r @ (root - point)
    desired_root = scene.data.xpos[oven_id] + oven_rot @ np.array([-.10, 0., .032])
    pre_root = desired_root - oven_rot[:, 0] * .32 - oven_rot[:, 1] * .06 + np.array([0., 0., .16])
    insertion_pre = pre_root.copy()
    insertion_pre[2] = desired_root[2] + .015
    goals = (
        pre_root - offset_oven,
        insertion_pre - offset_oven,
        desired_root - offset_oven + np.array([0., 0., .015]),
        desired_root - offset_oven,
    )
    for idx, goal in enumerate(goals):
        result = solve_ik(view, side, goal, rot_oven, max_iterations=400,
                          position_tolerance=.001, rotation_tolerance=.01)
        if not result.success and idx == 0:
            data.qpos[list(arm.qpos)] = HOME
            result = solve_ik(view, side, goal, rot_oven, max_iterations=400,
                              position_tolerance=.001, rotation_tolerance=.01)
        if not result.success:
            return False
        data.qpos[list(arm.qpos)] = result.q
    return True


def plan_grasp(scene, name, side="right", *, plan_approach=False, destination=None,
               approach_distance=.12, lift_height=.045):
    """Choose a reachable pre/grasp/lift triplet with actual robot clearance and minimal wrist spin.

    Checks the full robot against compiled geometry, including the parked arm,
    open door, food and handle posts. For tray/general pickups (where no fixed
    in-cavity orientation turn follows), ranks valid candidates within each tier
    by joint travel and joint-limit margin so 180-deg symmetric jaw rolls never
    spin q7 into its hard limit.
    """
    geometry = CollisionGeometry(scene)
    pairs = geometry.pairs()
    arm = scene.arms[side]
    lower, upper = joint_control_limits(scene.model, arm)
    q_cur = scene.data.qpos[list(arm.qpos)].copy()
    data = mujoco.MjData(scene.model)
    view = replace(scene, data=data)
    rejected = {"ik": 0, "clearance": 0, "approach": 0}
    ik_solver = solve_ik if destination == "oven" else solve_posture_ik

    # Tier 1 preserves the fast primary 80-candidate grid. Tier 2 only activates if
    # Tier 1 exhausts all candidates (extreme workspace corners / tight neighbours).
    tiers = [
        ((0., -15., -30., 15.), (0., -25., 25., -45., 45.), approach_distance, False),
        ((-50., -60., -70., -80., -45., 30., 45.), (0., -20., 20., -40., 40., -60., 60.), approach_distance, True),
        ((-22.5, -7.5, 7.5, 22.5), (-35., -12.5, 12.5, 35.), approach_distance, True),
    ]
    if approach_distance > .085:
        tiers.append(((0., -15., -30., -50., -65., -75., 15., 30.), (0., -25., 25., -45., 45., -60., 60.), .08, True))

    for pitches, yaws, dist, try_home_seed in tiers:
        tier_candidates = []
        for frame, point, rotation in grasp_candidates(scene, name, pitches=pitches, yaws=yaws):
            pre = point - rotation[:, 2] * dist
            data.qpos[:] = scene.data.qpos
            solutions = []
            minimum = float("inf")
            grasp_geometry = None
            targets = [pre + (point-pre)*t for t in np.linspace(0., 1., 9)]
            targets.append(point + [0., 0., lift_height])
            for index, target in enumerate(targets):
                result = ik_solver(view, side, target, rotation, max_iterations=400,
                                   position_tolerance=.001, rotation_tolerance=.01)
                if not result.success and index == 0 and try_home_seed:
                    data.qpos[list(arm.qpos)] = HOME
                    result = ik_solver(view, side, target, rotation, max_iterations=400,
                                       position_tolerance=.001, rotation_tolerance=.01)
                if not result.success:
                    rejected["ik"] += 1
                    break
                data.qpos[list(arm.qpos)] = result.q
                checker = geometry if index < len(targets)-1 else grasp_geometry
                checked_pairs = pairs if index < len(targets)-1 else np.asarray([
                    p for p in checker.pairs((name, name.removesuffix("_container")))
                    if not all(int(g) in checker.geoms for g in p)], dtype=int)
                # During the hypothetical lift the carrier follows the TCP. Its
                # original bar must not be mistaken for a stationary obstacle.
                distances = checker.distances(data.qpos, checked_pairs)
                minimum = min(minimum, float(distances.min()))
                if minimum < .001:
                    rejected["clearance"] += 1
                    break
                solutions.append(result.q.copy())
                if index == len(targets)-2:
                    grasp_geometry = CarriedGeometry(scene, data.qpos, side,
                                                    (name, name.removesuffix("_container")))
            if len(solutions) == len(targets):
                dest_qs = []
                grasp = MealGrasp(frame["geom_name"], point, rotation, pre, solutions[0], minimum)
                if destination == "tray":
                    # A reachable pickup can still leave an impossible wrist pose
                    # at the tray. Screen that end pose before touching the bar.
                    root = scene.data.xpos[scene.objects[name]]
                    support = scene.model.geom("tray_bottom").id
                    _, top = geometry_bounds(scene.model, scene.data, support)
                    lo, _ = object_bounds(scene, name)
                    desired = scene.data.geom_xpos[support].copy()
                    desired[0] += .11
                    desired[2] = top[2] + root[2]-lo[2] + .001
                    final = desired + point-root
                    reachable = True
                    for goal in (final+[0., 0., .10], final):
                        result = solve_posture_ik(view, side, goal, rotation, max_iterations=400,
                                                  position_tolerance=.001, rotation_tolerance=.01)
                        if not result.success:
                            reachable = False; break
                        data.qpos[list(arm.qpos)] = result.q
                        dest_qs.append(result.q.copy())
                    if not reachable:
                        rejected["ik"] += 1
                        continue
                elif destination == "oven":
                    if not _oven_destination_reachable(scene, view, data, arm, side, name, point, rotation):
                        rejected["ik"] += 1
                        continue
                    if plan_approach:
                        try:
                            grasp.approach_joints = approach_path(scene, grasp, side)
                        except ValueError:
                            rejected["approach"] += 1
                            continue
                    return grasp
                bar_rot = np.asarray(frame["rotation_world"])
                bar_sign = 1. if frame["geom_name"].endswith("left") else -1.
                skew_pen = 4.0 * (1. - float(np.clip(np.dot(rotation[:, 2], bar_sign * bar_rot[:, 0]), -1., 1.)))
                # In-oven extraction (approach_distance < 0.085) is immediately followed by
                # push_door (R_q7 ~ +1.25 rad); avoid landing at tray R_q7 ~ -2.4 rad (~220-deg unwind).
                post_door_pen = (
                    1.6 * abs(float(dest_qs[-1][6] - 1.15))
                    if (destination == "tray" and approach_distance < .085 and dest_qs)
                    else 0.
                )
                pre_cost, _, _, _ = path_kinematic_cost([q_cur, *solutions, *dest_qs], lower, upper)
                pre_cost += 1.2 * abs(float(solutions[0][6] - q_cur[6])) + skew_pen + post_door_pen
                tier_candidates.append((pre_cost, skew_pen + post_door_pen, grasp, solutions, dest_qs))

        if not tier_candidates:
            continue
        tier_candidates.sort(key=lambda item: item[0])
        if not plan_approach:
            return tier_candidates[0][2]

        best_with_approach = None
        evaluated = 0
        for _, skew_pen, grasp, solutions, dest_qs in tier_candidates:
            try:
                grasp.approach_joints = approach_path(scene, grasp, side)
            except ValueError:
                rejected["approach"] += 1
                continue
            full_cost, min_m, _, max_sp = path_kinematic_cost(
                [q_cur, *grasp.approach_joints, *solutions[1:], *dest_qs], lower, upper
            )
            full_cost += .8 * abs(float(solutions[0][6] - q_cur[6])) + skew_pen
            if min_m >= .22 and max_sp <= 1.35 and skew_pen < 1.5 and best_with_approach is None:
                return grasp
            if best_with_approach is None or full_cost < best_with_approach[0]:
                best_with_approach = (full_cost, grasp)
            evaluated += 1
            if evaluated >= 3:
                break
        if best_with_approach is not None:
            return best_with_approach[1]
    raise ValueError(f"NO_GEOMETRIC_MEAL_GRASP: {name}: {rejected}")


def approach_path(scene, grasp, side="right"):
    """Try a direct approach, then two raised doglegs or local bridge; no graph search.

    Cartesian samples use 20mm/nominal 5deg divisions; joint-edge samples <=0.035rad are
    checked against the actual full robot geometry. This is a sampled plan,
    not a continuous collision certificate or a physics success claim.
    """
    arm = scene.arms[side]
    geometry = CollisionGeometry(scene)
    # The fingers stay fixed during this arm-only route. Opposing pads may
    # intentionally touch when the empty jaws are closed for button pressing;
    # their invariant self-contact is not a scene obstacle.
    finger_bodies = {int(scene.model.geom_bodyid[g]) for g in arm.pad_geoms}
    pads = {g for g in geometry.active if int(scene.model.geom_bodyid[g]) in finger_bodies}
    pairs = np.asarray([p for p in geometry.pairs()
                        if not all(int(g) in pads for g in p)], dtype=int)
    start, start_rotation = tcp_pose(scene.data, arm)
    routes = [(grasp.pre,)]
    for lift in (.12, .24):
        z = max(start[2], grasp.pre[2]) + lift
        routes.append((np.array([*start[:2], z]),
                       np.array([*grasp.pre[:2], z]), grasp.pre))
    for route_index,route in enumerate(routes):
        if route_index==1 and side=='right':
            curved=_curved_free_approach(scene,grasp,geometry,pairs,start,start_rotation)
            if curved is not None:return curved
        data = mujoco.MjData(scene.model)
        data.qpos[:] = scene.data.qpos
        view = replace(scene, data=data)
        path = []
        position, rotation = start.copy(), start_rotation.copy()
        good = True
        for end in route:
            qa, qb = np.empty(4), np.empty(4)
            mujoco.mju_mat2Quat(qa, rotation.ravel())
            mujoco.mju_mat2Quat(qb, grasp.rotation.ravel())
            if qa @ qb < 0: qb *= -1
            angle = 2 * math.acos(float(np.clip(qa @ qb, -1., 1.)))
            count = max(1, math.ceil(np.linalg.norm(end-position)/.02), math.ceil(angle/math.radians(5)))
            for t in np.linspace(0., 1., count+1)[1:]:
                quat = (1-t)*qa+t*qb; quat /= np.linalg.norm(quat)
                mat = np.empty(9); mujoco.mju_quat2Mat(mat, quat)
                result = solve_posture_ik(view, side, position+(end-position)*t, mat.reshape(3, 3),
                                          max_iterations=280, position_tolerance=.001, rotation_tolerance=.01)
                if not result.success:
                    good = False; break
                previous = data.qpos.copy()
                candidate = previous.copy(); candidate[list(arm.qpos)] = result.q
                samples = max(1, math.ceil(np.max(np.abs(candidate-previous))/.035))
                if any(geometry.min_distance(previous+(candidate-previous)*f, pairs) < .001
                       for f in np.linspace(0., 1., samples+1)):
                    good = False; break
                data.qpos[:] = candidate
                path.append(result.q.copy())
            if not good: break
            position, rotation = np.asarray(end).copy(), grasp.rotation.copy()
        if good:
            return path
    bridged = _local_posture_bridge(scene, grasp, side, geometry, pairs, start)
    if bridged is not None:
        return bridged
    raise ValueError("NO_SIMPLE_MEAL_APPROACH: " + grasp.handle)


def _local_posture_bridge(scene, grasp, side, geometry, pairs, start):
    """Bridge local wrist-branch transitions in front of fixtures without detouring to home."""
    arm = scene.arms[side]
    m = scene.model
    q_full_cur = scene.data.qpos.copy()
    q_cur = q_full_cur[list(arm.qpos)].copy()

    def _edge_clear(qa_arm, qb_arm, margin=.004):
        fa = q_full_cur.copy(); fa[list(arm.qpos)] = qa_arm
        fb = q_full_cur.copy(); fb[list(arm.qpos)] = qb_arm
        steps = max(4, int(math.ceil(float(np.max(np.abs(qb_arm - qa_arm))) / .025)))
        for t in np.linspace(0., 1., steps + 1):
            if geometry.min_distance(fa + (fb - fa) * t, pairs) < margin:
                return None
        return [qa_arm + (qb_arm - qa_arm) * t for t in np.linspace(0., 1., steps + 1)[1:]]

    data = mujoco.MjData(m)
    data.qpos[:] = q_full_cur
    data.qpos[list(arm.qpos)] = HOME
    view = replace(scene, data=data)
    r_pre = solve_posture_ik(view, side, np.asarray(grasp.pre), grasp.rotation,
                             max_iterations=450, position_tolerance=.001, rotation_tolerance=.01)
    if not r_pre.success:
        return None
    direct = _edge_clear(q_cur, r_pre.q)
    if direct is not None:
        return direct
    if side == "right":
        oven = m.body("microwave").id
        away = -scene.data.xmat[oven].reshape(3, 3)[:, 0]
        mid_base = .5 * (np.asarray(start) + np.asarray(grasp.pre))
        for d_away, dz in ((.14, .04), (.22, .06), (.26, .08)):
            data.qpos[:] = q_full_cur
            data.qpos[list(arm.qpos)] = HOME
            r_mid = solve_posture_ik(view, side, mid_base + away * d_away + np.array([0., 0., dz]),
                                     grasp.rotation, max_iterations=400,
                                     position_tolerance=.0015, rotation_tolerance=.01)
            if not r_mid.success:
                continue
            leg1 = _edge_clear(q_cur, r_mid.q)
            if leg1 is None:
                continue
            leg2 = _edge_clear(r_mid.q, r_pre.q)
            if leg2 is not None:
                return leg1 + leg2
    return None


def _curved_free_approach(scene,grasp,geometry,pairs,start,start_rotation):
    """Small front-of-oven arcs before raising the arm or returning home.

    Only empty-hand approaches use this route. Every joint edge is sampled
    against the same full robot/scene geometry and1mm margin as the fallback.
    """
    arm=scene.arms['right'];m=scene.model
    oven=m.body('microwave').id;away=-scene.data.xmat[oven].reshape(3,3)[:,0]
    qa,qb=np.empty(4),np.empty(4)
    mujoco.mju_mat2Quat(qa,start_rotation.ravel());mujoco.mju_mat2Quat(qb,grasp.rotation.ravel())
    if qa@qb<0:qb=-qb
    angle=2*math.acos(float(np.clip(qa@qb,-1.,1.)))
    for distance in (.06,.12,.18,.24):
        for height in (0.,.08):
            controls=np.array([start,start+away*distance+[0,0,height],
                               grasp.pre+away*distance+[0,0,height],grasp.pre])
            length=sum(np.linalg.norm(b-a) for a,b in zip(controls,controls[1:]))
            count=max(8,math.ceil(length/.015),math.ceil(angle/math.radians(5)))
            data=mujoco.MjData(m);data.qpos[:]=scene.data.qpos;view=replace(scene,data=data);path=[]
            for t in np.linspace(0,1,count+1)[1:]:
                position=(1-t)**3*controls[0]+3*(1-t)**2*t*controls[1]+3*(1-t)*t*t*controls[2]+t**3*controls[3]
                u=t*t*(3-2*t);quat=(1-u)*qa+u*qb;quat/=np.linalg.norm(quat)
                mat=np.empty(9);mujoco.mju_quat2Mat(mat,quat)
                result=solve_posture_ik(view,'right',position,mat.reshape(3,3),max_iterations=400,
                                        position_tolerance=.001,rotation_tolerance=.01)
                if not result.success:break
                previous=data.qpos.copy();candidate=previous.copy();candidate[list(arm.qpos)]=result.q
                samples=max(1,math.ceil(np.max(np.abs(candidate-previous))/.025))
                if any(geometry.min_distance(previous+(candidate-previous)*f,pairs)<.001
                       for f in np.linspace(0,1,samples+1)):break
                data.qpos[:]=candidate;path.append(result.q.copy())
            else:return path
    return None
