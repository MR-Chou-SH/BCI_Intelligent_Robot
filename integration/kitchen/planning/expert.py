"""Geometry-driven experts reusing the existing FR3 controller and public gates.

All live motions go through KitchenPlatform.request. IK uses detached data;
there are no live object/device qpos writes, attachments or threshold changes.
"""
from __future__ import annotations
import copy
import json
import math
import time

import mujoco
import numpy as np

from robot_arm.kitchen.control import solve_ik, tcp_pose
from robot_arm.kitchen.registry import geometry_bounds, object_bounds
from robot_arm.kitchen.contact import object_geom_ids
from robot_arm.kitchen.limits import joint_control_limits
from integration.kitchen.planning.reference_trajectories import ASSETS, inspect

from integration.kitchen.planning.common import (
    DOWN, rz, ExpertFailure, reference_calls_between, banana_tray_rotations,
    path_kinematic_cost, solve_posture_ik,
)
from .motion import ExpertMotion
from integration.kitchen.tasks.execution import TaskExecution

class KitchenExpert(TaskExecution,ExpertMotion):
    def __init__(self, platform, client, *, wall_seconds=1200, write_checkpoints=False, motion_profile="standard",
                 funnel_profile=None):
        from .speed import PROFILES
        from .funnel import FUNNEL_PROFILES
        if motion_profile not in PROFILES:raise ValueError("Unknown motion profile")
        if funnel_profile is None:
            funnel_profile = "p0" if getattr(platform, "initialization_profile", "fixed") == "research" else "none"
        if funnel_profile not in FUNNEL_PROFILES:
            raise ValueError("Unknown funnel profile")
        self.motion_profile=motion_profile
        self.funnel_profile=funnel_profile
        self.write_checkpoints = write_checkpoints
        self.platform, self.scene, self.client = platform, platform.scene, client
        self.deadline = time.monotonic() + wall_seconds
        self.stage = "initialized"
        self.events = []
        self.contract = None
        self.held = None
        self.last_target_position = None
        self.dual_rotation = DOWN.copy()
        # Direct-fast collection: planned frame batches are time-compressed on
        # the way out (1 = off). Per-target caps keep e.g. the button at 1x.
        self.time_compression = 1.
        self.compression_caps = {}
        self.direct_grip_force = None
        self._funnel_seed = int((getattr(platform, "episode", None) or {}).get("seed", getattr(platform.scene, "seed", 0)))
        self._funnel_case_id = ""
        self._funnel_counter = 0
        self.home = {side: self.scene.data.qpos[list(arm.qpos)].copy() for side, arm in self.scene.arms.items()}

    def _funnel_rng(self, tag):
        from .funnel import funnel_rng
        self._funnel_counter += 1
        return funnel_rng(self._funnel_seed, self._funnel_case_id, f"{tag}:{self._funnel_counter}")

    def prepare_funnel_start(self, case):
        """Optionally move empty arms to a collision-checked perturbed start pose before recording."""
        if self.funnel_profile != "p0" or self.held or self.contract:
            return
        from .funnel import sample_start_arm_q
        self._funnel_case_id = case.get("case_id", case.get("task", ""))
        rng = self._funnel_rng("start_pose")
        # Retain ~25% canonical home_q starts so the exact evaluation origin stays centered in training data.
        if rng.random() < .25:
            self.mark("funnel_start_pose", mode="canonical_home")
            return
        task = case.get("task", "")
        if task in ("L1", "L2"):
            sides = (("left", .045, -.030, .045, 10., 5.), ("right", .025, -.020, .025, 6., 3.))
        elif task in ("R1", "R2", "R3", "R4", "R5", "D03"):
            sides = (("right", .045, -.030, .045, 10., 5.), ("left", .025, -.020, .025, 6., 3.))
        else:
            sides = (("left", .045, -.030, .045, 10., 5.), ("right", .045, -.030, .045, 10., 5.))
        applied = {}
        for side, xy_m, z_lo, z_hi, yaw_deg, tilt_deg in sides:
            q_cand, offset = sample_start_arm_q(
                self, side, rng, xy_m=xy_m, z_lo=z_lo, z_hi=z_hi,
                yaw_deg=yaw_deg, tilt_deg=tilt_deg,
            )
            if q_cand is not None:
                self.joints(side, q_cand, speed=.012)
                applied[side] = offset
        if applied:
            self.wait(.16)
        self.mark("funnel_start_pose", mode="perturbed" if applied else "fallback_home", offsets_m=applied)

    def _funnel_pre_approach(self, side, anchor_pos, anchor_rot, *, local_ranges,
                             yaw_deg=6., tilt_deg=4., tag="pre", target_q=None, prob=.75):
        """Route through a collision-checked perturbed pre-approach waypoint that funnels into anchor."""
        if self.funnel_profile != "p0" or self.held or self.contract:
            return False
        from .funnel import sample_pre_approach_pose
        rng = self._funnel_rng(tag)
        if rng.random() >= prob:
            return False
        sampled = sample_pre_approach_pose(
            self, side, anchor_pos, anchor_rot, rng,
            local_ranges=local_ranges, yaw_deg=yaw_deg, tilt_deg=tilt_deg, target_q=target_q,
        )
        if sampled is None:
            return False
        leg1, pos_pre, _, local_off = sampled
        self.mark("funnel_pre_approach", side=side, tag=tag, local_offset_m=local_off, pos_world_m=pos_pre.tolist())
        self.stream_joints(side, leg1, speed=.010)
        return True


    def pick(self, side, name, *, in_oven=False, destination=None):
        self.mark("pick_approach", target=name)
        # No forced home reset: the vertical lift to `high` below is the safe
        # transit, so motion continues from the current pose (user direction).
        view = self.view()
        body = self.scene.objects[name]
        center = view.data.xpos[body].copy()
        if in_oven:oven_r=view.data.xmat[self.scene.model.body('microwave').id].reshape(3,3).copy()
        if name.endswith("_container"):
            from .meal_geometry import plan_grasp
            try:
                grasp = plan_grasp(view, name, side, plan_approach=True, destination=destination,
                                   approach_distance=.06 if in_oven else .12,
                                   lift_height=.035 if in_oven else .045)
                approach = grasp.approach_joints
            except ValueError as error:
                # A home detour is a last resort after current-pose geometry
                # planning fails, never an unconditional skill boundary.
                self.mark("route_home_fallback",side=side,reason=str(error))
                self.return_home(side)
                view=self.view()
                try:
                    grasp=plan_grasp(view,name,side,plan_approach=True,destination=destination,
                                     approach_distance=.06 if in_oven else .12,
                                     lift_height=.035 if in_oven else .045)
                    approach=grasp.approach_joints
                except ValueError as retry_error:raise ExpertFailure(str(retry_error)) from retry_error
            point, rotation = grasp.point, grasp.rotation
            self.mark("meal_geometric_grasp", target=name, handle=grasp.handle,
                      position_world_m=point.tolist(), clearance_m=grasp.clearance_m,
                      approach_waypoints=len(approach))
            if not in_oven and getattr(self, "funnel_profile", "none") == "p0":
                funneled_meal = self._funnel_pre_approach(
                    side, grasp.pre, grasp.rotation,
                    local_ranges=((-.032, .032), (-.032, .032), (-.050, -.015)),
                    yaw_deg=7., tilt_deg=4., tag="meal_pick_pre_" + name,
                    target_q=approach[-1], prob=.65,
                )
                if funneled_meal:
                    from .meal_geometry import approach_path
                    try:
                        approach = approach_path(self.view(), grasp, side)
                    except ValueError:
                        approach = [np.asarray(approach[-1], dtype=float)]
        else:
            point = center + [0, 0, -.005]
            rotation = DOWN
            # The tomato sits nearest the left arm base, so a straight-down
            # wrist folds an upper link into the 2mm counter margin. A sphere
            # tolerates any tool yaw, so tilt the grasp 30 deg to keep the
            # wrist and elbow up without moving the object.
            if name=="tomato":rotation=DOWN@rz(math.radians(30))
            if name=="pear":point=view.data.xipos[body].copy()+[0,0,.030]
            # The banana body's centre of mass sits near its root; grasping
            # 20mm above it left a long gravity lever that crept ~1 deg/s
            # through the pads during the 18s tray traverse. 10mm grazed the
            # counter and sink wall at 1.96mm, so use 15mm and carry it faster.
            if name == "banana":
                point[2] += .015
                b_rot = view.data.xmat[body].reshape(3, 3)
                b_yaw = math.atan2(float(b_rot[1, 0]), float(b_rot[0, 0]))
                if b_yaw > math.pi / 2:
                    b_yaw -= math.pi
                elif b_yaw < -math.pi / 2:
                    b_yaw += math.pi
                # DOWN has local +Z pointing along world -Z, so world-Z rotation must left-multiply.
                rotation = rz(b_yaw) @ DOWN
        curved=False
        acquire=self.free_contract(side,name,"acquire")
        if side=="left" and not name.endswith("_container"):
            if getattr(self, "funnel_profile", "none") == "p0":
                in_basket = bool(self.obj(name).get("in_basket"))
                xy_span = .020 if in_basket else .030
                hover_z = .110 if in_basket else .085
                hover_anchor = np.asarray(point, dtype=float) + np.array([0., 0., hover_z])
                hover_rot = rotation.copy()
                if name == "banana":
                    arm_l = view.arms[side]
                    q7_now = float(view.data.qpos[list(arm_l.qpos)][6])
                    best_rot = None
                    for flip in (0., math.pi):
                        cand_r = rotation @ rz(flip)
                        r_h = solve_posture_ik(view, side, hover_anchor, cand_r, max_iterations=300,
                                               position_tolerance=.002, rotation_tolerance=.015)
                        if r_h.success:
                            d7 = abs(float(r_h.q[6]) - q7_now)
                            if best_rot is None or d7 < best_rot[0]:
                                best_rot = (d7, cand_r)
                    if best_rot is not None:
                        hover_rot = best_rot[1]
                self._funnel_pre_approach(
                    side, hover_anchor, hover_rot,
                    local_ranges=((-xy_span, xy_span), (-xy_span, xy_span), (-.055, -.005)),
                    yaw_deg=6. if name == "banana" else 8.,
                    tilt_deg=3. if name == "banana" else 4.,
                    tag="fruit_pick_pre_" + name, prob=.65,
                )
            try:
                base=rotation.copy()
                if name == "banana":
                    # Parallel jaws have 180-deg symmetry: compare both jaw flips so wrist q7
                    # never winds near its limit, only falling back to small skew if 0 deg is blocked.
                    for angle in (0., 10., -10., 18., -18.):
                        sym_cands = []
                        for flip in (0., math.pi):
                            candidate = base @ rz(math.radians(angle) + flip)
                            try:
                                gp = self.balanced_grasp_point(side, name, point, candidate)
                                sym_cands.append((gp, candidate))
                            except ExpertFailure as err:
                                if "GRASP_CENTRING_IK_FAILED" not in str(err):
                                    raise
                        if sym_cands:
                            chosen = self.select_fruit_curve(sym_cands, mode="approach", target=name, acquire=acquire)
                            if chosen is not None:
                                point, rotation = chosen
                                curved = True
                                break
                else:
                    for angle in (0., 20., -20., 40., -40.):
                        candidate=base@rz(math.radians(angle))
                        curved=self.fruit_curve(point,candidate,mode="approach",target=name,acquire=acquire)
                        if curved:
                            rotation=candidate
                            break
            except ExpertFailure as error:
                if "GRASP_CENTRING_IK_FAILED" not in str(error):raise
        merged=False
        if name.endswith('_container') and self.motion_profile=='faster':
            merged=self.meal_grasp_route(approach,point,rotation,acquire)
            if not merged:self.mark('meal_grasp_route_fallback',target=name)
        if not curved and not merged:
            if side=="left":self.mark("fruit_legacy_approach",target=name,reason="CHECKED_CURVE_CANDIDATES_EXHAUSTED")
            if in_oven:
                pre = point - rotation[:,2]*.20
            else:
                # Both carriers now have a raised outboard bar; keep the burger's
                # original stand-off. The hotdog approach still needs routing work
                # (it grazes the neighbouring burger bar), tracked in the run log.
                clearance=.35 if self.obj(name).get("in_basket") else .18
                pre = point - rotation[:,2]*clearance
            # Change orientation with clearance above the object before descent.
            # This must raise the tool, not only cap it: the previous `min` kept a
            # home-height TCP at ~1.0m and swept the 156mm fingers into the tomato
            # and the open microwave handle.
            high,initial_rotation=tcp_pose(view.data,self.scene.arms[side])
            # Reorient in place at the current TCP. Forcing the TCP up to 1.15m
            # while keeping the previous (e.g. door-grasp) orientation was outside
            # the right arm's envelope after opening the door.
            high=high.copy()
            qa,qb=np.zeros(4),np.zeros(4)
            mujoco.mju_mat2Quat(qa,initial_rotation.ravel());mujoco.mju_mat2Quat(qb,rotation.ravel())
            if np.dot(qa,qb)<0:qb=-qb
            if name.endswith("_container"):
                # This geometry-checked approach already includes wrist turn
                # and translation. Give it one clock instead of settling at
                # every intermediate IK solution.
                self.stream_joints(side,approach,speed=.010)
            else:
                orientations=[]
                for fraction in np.linspace(0,1,13)[1:]:
                    quat=(1-fraction)*qa+fraction*qb;quat/=np.linalg.norm(quat)
                    mat=np.empty(9);mujoco.mju_quat2Mat(mat,quat)
                    orientations.append((high.copy(),mat.reshape(3,3).copy()))
                if not self.continuous_poses(side,orientations,speed=.006):
                    for position,orientation in orientations:self.point(side,position,orientation)
            # Continuous transit needs a via point, not a straight line through the
            # worktop fixtures: move diagonally at 1.28m above the target, then
            # descend along the approach axis. The old home reset hid this by
            # approaching from a fixed side.
            via=np.array([float(pre[0]),float(pre[1]),max(1.28,float(high[2]))])
            if not name.endswith("_container"):
                # A fixed 1.28m waypoint is outside the apple seed0 workspace.
                # Lower only this free transit waypoint; preserve grasp poses.
                for height in (via[2],1.24,1.20,1.16):
                    if height<float(pre[2])+.04:continue
                    candidate=via.copy();candidate[2]=height
                    if solve_ik(self.view(),side,candidate,rotation,max_iterations=400,
                                position_tolerance=.0015,rotation_tolerance=.003).success:
                        via=candidate;break
                self.line(side,via,rotation)
                self.line(side,pre,rotation)
            self.line(side, point - rotation[:,2]*.025, rotation)
            if name=="banana":
                point=self.balanced_grasp_point(side,name,point,rotation)
        acquire = self.free_contract(side, name, "acquire")
        if not curved and not merged:self.line(side, point, rotation, acquire, spacing=.006)
        value = .05 if name.endswith("_container") else .04 if name in ("banana", "tomato") else .025
        if name=="pear" and "pear" in self.platform.controller.devices.cleaned:value=.04
        self.grip(side, value, acquire)
        f = self.feedback()["contact_execution"]
        if f["measured_grasp_age_s"] < .05:
            raise ExpertFailure("NO_BILATERAL_50MS: " + name)
        carry = self.free_contract(side, name, "carry")
        self.mark("pick_lift", target=name)
        lift_distance = .035 if in_oven else .06 if side=="left" else .18
        if in_oven:
            pose=self.view()
            ceiling=geometry_bounds(pose.model,pose.data,pose.model.geom("microwave_top").id)[0][2]
            hand_top=max(geometry_bounds(pose.model,pose.data,g)[1][2]
                         for g in range(pose.model.ngeom)
                         if pose.model.body(int(pose.model.geom_bodyid[g])).name.startswith("right_umi"))
            lift_distance=min(lift_distance,float(ceiling-hand_top-.012))
            if lift_distance < .035:
                raise ExpertFailure("OVEN_EXTRACTION_HEADROOM_BELOW_35MM")
        self.line(side, point + [0, 0, lift_distance], rotation, carry, ramp=True)
        # Lift height and measured grasp are checked below; do not insert a
        # fixed one-second hold between lift and transport.
        if self.obj(name)["position_world_m"][2] < center[2] + .03:
            raise ExpertFailure("NO_30MM_LIFT: " + name)
        self.held = (side, name)
        self.mark("pick_qualified", target=name)
        self.save_checkpoint("picked_" + name)
        if in_oven:
            here = tcp_pose(self.view().data, self.scene.arms[side])[0]
            self.line(side, here - oven_r[:, 0] * .28, rotation, carry)


    def place(self, label, *, slot=0., defer_oven_exit=False):
        side, name = self.held
        self.mark("place_approach", target=name, support=label)
        view = self.view()
        arm = self.scene.arms[side]
        tcp, rotation = tcp_pose(view.data, arm)
        root = view.data.xpos[self.scene.objects[name]].copy()
        offset = root - tcp
        support = {"tray": "tray_bottom", "basket": "basket_bottom", "oven": "microwave_bottom"}[label]
        geom = self.scene.model.geom(support).id
        lo, hi = object_bounds(view, name)
        support_lo, support_hi = geometry_bounds(self.scene.model, view.data, geom)
        center = view.data.geom_xpos[geom].copy()
        tray_frame = None
        if label=='tray':
            tray_frame=view.data.xmat[self.scene.objects['wood_tray']].reshape(3,3)
            center+=tray_frame[:,0]*slot
            if getattr(self, "funnel_profile", "none") == "p0":
                from .funnel import sample_tray_slot_offset
                tray_off = sample_tray_slot_offset(name, self._funnel_rng("tray_slot_" + name))
                center += tray_frame[:, 0] * tray_off[0] + tray_frame[:, 1] * tray_off[1]
                self.mark("funnel_tray_slot", target=name, offset_xy_m=tray_off.tolist())
        else:center[:2]+=np.array([slot,0])
        if label=="basket":
            basket_frame=view.data.geom_xmat[geom].reshape(3,3)
            if name=="banana":
                # The curved fruit can roll towards the faucet/rear wall after
                # opening. Reserve room for the full finger-holder closure sweep
                # on the next pick, instead of placing its root at the wall side.
                inset=min(.04,.35*float(view.model.geom_size[geom][1]))
                center-=basket_frame[:,1]*inset
                self.mark("basket_regrasp_clearance",target=name,inset_m=inset)
            if getattr(self, "funnel_profile", "none") == "p0":
                from .funnel import sample_basket_slot_offset
                b_off = sample_basket_slot_offset(name, self._funnel_rng("basket_slot_" + name))
                center += basket_frame[:, 0] * b_off[0] + basket_frame[:, 1] * b_off[1]
                self.mark("funnel_basket_slot", target=name, offset_xy_m=b_off.tolist())
        if label == "oven":
            # Align the whole carrier with the cavity before entering its mouth.
            oven = self.scene.model.body("microwave").id
            desired_body = view.data.xmat[oven].reshape(3, 3).copy()
            # Keep the carrier inside the front of the cavity so the wrist
            # remains outside the roof lip with the steeper handle grasp,
            # while leaving ~8mm front-lip margin inside in_microwave's -0.20m bound.
            local = np.array([-.093, 0., .032])
            desired_root = view.data.xpos[oven] + desired_body @ local
            self.orient_payload(desired_body)
            view = self.view(); tcp, rotation = tcp_pose(view.data, arm)
            root = view.data.xpos[self.scene.objects[name]].copy(); offset = root - tcp
            ceiling=geometry_bounds(view.model,view.data,view.model.geom("microwave_top").id)[0][2]
            hand_top=max(geometry_bounds(view.model,view.data,g)[1][2]
                         for g in range(view.model.ngeom)
                         if view.model.body(int(view.model.geom_bodyid[g])).name.startswith("right_umi"))
            entry_raise=min(.015,float(ceiling-(hand_top-root[2])-desired_root[2]-.012))
            if entry_raise < .015:
                raise ExpertFailure("OVEN_INSERTION_HEADROOM_BELOW_15MM")
            # Approach on the cavity's side opposite the door hinge. The
            # centreline approach intersects the open panel's front corner.
            # Primary corridor height is +0.16 m; if IK reaches a workspace limit
            # mid-corridor on an extreme seed, try alternate safe corridor heights.
            from .route_flow import rounded_oven_carry
            def _reachable(tcp_target):
                return solve_ik(self.view(),side,np.asarray(tcp_target),rotation,max_iterations=400).success
            self.mark("meal_oven_front_corridor",target=name)
            self.mark("meal_oven_insert",entry_raise_m=entry_raise)
            target = desired_root - offset
            corridor_candidates = []
            for corridor_z in (.16, .12, .08, .20):
                pre_root = desired_root - desired_body[:, 0] * .32 - desired_body[:,1]*.06 + [0, 0, corridor_z]
                first=np.array([root[0],-.34,pre_root[2]])-offset
                for y in (-.34,-.30,-.26,-.22,-.18,-.14):
                    candidate=np.array([root[0],y,pre_root[2]])-offset
                    if _reachable(candidate): first=candidate; break
                second=np.array([.62,-.34,pre_root[2]])-offset
                for x in (.62,.58,.54,.50,.46,.42):
                    found=None
                    for y in (-.34,-.30,-.26,-.22):
                        candidate=np.array([x,y,pre_root[2]])-offset
                        if _reachable(candidate): found=candidate; break
                    if found is not None: second=found; break
                insertion_pre=pre_root.copy(); insertion_pre[2]=desired_root[2]+entry_raise
                positions=[first,second,pre_root-offset,insertion_pre-offset,
                           desired_root-offset+[0,0,entry_raise],target]
                rounded=rounded_oven_carry(self.view(),positions,rotation,
                    (name,name.removesuffix('_container')))
                if rounded is not None:
                    self.mark('oven_entry_route_started',target=name)
                    path,clearance=rounded
                    self.mark('oven_outer_corners_rounded',radius_m=.015,minimum_sampled_m=clearance)
                    self.stream_joints(side,path,self.contract,speed=.006)
                    break
                corridor_candidates.append(positions)
            else:
                self.mark('oven_entry_route_started',target=name)
                for positions in corridor_candidates:
                    start=tcp_pose(self.view().data,arm)[0];poses=[]
                    for end in positions:
                        count=max(1,math.ceil(np.linalg.norm(end-start)/.008))
                        poses.extend((start+(end-start)*t,rotation) for t in np.linspace(0,1,count+1)[1:])
                        start=np.asarray(end)
                    if self.continuous_poses(side,poses,self.contract,speed=.006):
                        break
                else:
                    raise ExpertFailure('OVEN_ENTRY_ROUTE_IK_FAILED')
            self.mark('oven_entry_route_complete',target=name)
        else:
            curved_place = False
            if label == "tray" and name == "banana" and side == "left":
                # Align banana along +/-tray_Y simultaneously during the carry arc so shoulder
                # swing naturally supplies most of the yaw (~17 deg wrist delta vs ~180 deg).
                self.grip("left", .05, self.contract, minimum_force=8.)
                view = self.view()
                tcp, rotation = tcp_pose(view.data, arm)
                b_id = self.scene.objects[name]
                root = view.data.xpos[b_id].copy()
                body_rot = view.data.xmat[b_id].reshape(3, 3).copy()
                b_jnt = int(view.model.body_jntadr[b_id])
                b_adr = int(view.model.jnt_qposadr[b_jnt])
                carry_cands = []
                for desired_body in banana_tray_rotations(body_rot, tray_frame):
                    scratch = self.view()
                    scratch.data.qpos[b_adr:b_adr + 3] = [0., 0., 1.]
                    mujoco.mju_mat2Quat(scratch.data.qpos[b_adr + 3:b_adr + 7], desired_body.ravel())
                    mujoco.mj_kinematics(scratch.model, scratch.data)
                    lo_d, _ = object_bounds(scratch, name)
                    desired_root = np.array([center[0], center[1], support_hi[2] + (1. - lo_d[2]) + .001])
                    rot_cand = desired_body @ (body_rot.T @ rotation)
                    off_cand = desired_body @ (body_rot.T @ (root - tcp))
                    carry_cands.append((desired_root - off_cand, rot_cand))
                chosen = self.select_fruit_curve(carry_cands, mode="carry", target=name,
                                                 payload=(name,), support=support)
                if chosen is not None:
                    target, rotation = chosen
                    curved_place = True
                    axis = tray_frame.T @ self.view().data.xmat[b_id].reshape(3, 3)[:, 0]
                    self.mark("banana_tray_alignment", long_axis_tray=axis.tolist(), mode="simultaneous_carry")
                    if abs(axis[1]) < .95:
                        self.align_banana_for_tray()
                        view = self.view()
                        tcp, rotation = tcp_pose(view.data, arm)
                        root = view.data.xpos[b_id].copy()
                        lo, _ = object_bounds(view, name)
                        offset = root - tcp
                        target = center - offset
                        target[2] = support_hi[2] + (root[2] - lo[2]) + .001 - offset[2]
                        curved_place = False
                else:
                    self.align_banana_for_tray()
                    view = self.view()
                    tcp, rotation = tcp_pose(view.data, arm)
                    root = view.data.xpos[b_id].copy()
                    lo, _ = object_bounds(view, name)
                    offset = root - tcp
            if not curved_place:
                target = center - offset
                target[2] = support_hi[2] + (root[2] - lo[2]) + .001 - offset[2]
                curved_place=side=="left" and self.fruit_curve(target,rotation,mode="carry",target=name,
                                                             payload=(name,),support=support)
                if side=='right' and name.endswith('_container'):
                    curved_place=self.meal_place_curve(target,rotation,name,support)
                if curved_place and side=='left':target=self.last_fruit_curve_endpoint.copy()
            if not curved_place:
                if side=="left":self.mark("fruit_legacy_place",target=name,reason="CHECKED_CURVE_CANDIDATES_EXHAUSTED")
                top = target.copy()
                top[2] = target[2]+.10 if name.endswith("_container") else 1.06 if label == "tray" else 1.07
                if label == "tray":
                    corridor = tcp.copy(); corridor[1] = center[1]; corridor[2] = top[2]
                    self.line(side, corridor, rotation, ramp=True, speed=.011 if name=="banana" else .008)
                self.line(side, top, rotation, ramp=True,speed=.011 if name=="banana" else .008)
        if label!="oven" and not curved_place:self.line(side,target,rotation,spacing=.008,ramp=True)
        # Settle the supported load before opening; no assumed release height.
        from robot_arm.kitchen.contact_v4 import BASKET_SUPPORT_GEOMS
        support_geoms = BASKET_SUPPORT_GEOMS if label == "basket" else [support]
        devices = self.platform.controller.devices
        self.settle_until_supported(name, support_geoms)
        # A fast carry can leave the load a few mm higher in the pads; search
        # further down for measured support, still 1mm at a time.
        for _ in range(8 if getattr(self,'time_compression',1.)<=1 else 20):
            if devices.supports(name, support_geoms): break
            target[2] -= .001
            self.point(side, target, rotation)
        if not devices.supports(name, support_geoms):
            raise ExpertFailure("NO_SUPPORT_BEFORE_RELEASE: " + name)
        # While the hand still pinches the object it shares the load with
        # the support. Transfer weight by gradually opening, rather than
        # repeatedly changing height to force full weight onto the support.
        # Native support above and final quiet/pad-separation gates remain.
        self.wait_payload_quiet((name,),max_seconds=.4)
        release = self.free_contract(side, name, "release")
        self.grip(side, 0., release)
        if name=="banana":
            self.peel_release(side,name,rotation,release)
        here=tcp_pose(self.view().data,arm)[0]
        # Lift clear of the object before certifying separation: the pads are
        # 156mm long and 18mm left the banana waist 0.114mm inside pad110. Rise
        # 60mm along world +Z so the finger tips clear the object top. The first
        # millimetres still graze the banana, so lift at half speed (0.004
        # rad/frame): the default 0.008 spun it to 4.29rad/s, over the 4.0
        # payload spin gate. The release-travel bound is 120mm; acquire stays 30.
        if name.endswith("_container"):
            # Raised bars sit inside long fingers. Withdraw along the tool
            # axis before rising, rather than hooking the bar from below; if
            # -rotation[:,2] points past the arm's far reach boundary at the
            # tray edge, fall back to a vertical +Z withdrawal with open jaws.
            withdraw_goals = [here - rotation[:, 2] * d for d in (.040, .030, .020, .060, .080)]
            withdraw_goals.extend([here + np.array([0., 0., .060]), here + np.array([0., 0., .045])])
            for goal in withdraw_goals:
                result = solve_posture_ik(self.view(), side, goal, rotation, max_iterations=400,
                                          position_tolerance=.001, rotation_tolerance=.01)
                if result.success:
                    self.line(side,goal,rotation,release,spacing=.008,speed=.004)
                    break
            else:
                raise ExpertFailure("NO_REACHABLE_HANDLE_WITHDRAWAL")
            # Continuous withdrawal already supplies separation time; only
            # wait for the measured condition if it is not yet established.
            for _ in range(3):
                if self.feedback()['contact_execution']['measured']['grasp'].get('pads_separated'):break
                self.wait(.04)
            if not self.feedback()["contact_execution"]["measured"]["grasp"].get("pads_separated"):
                raise ExpertFailure("MEAL_RELEASE_PADS_NOT_SEPARATED")
        else:
            self.line(side, here + np.array([0.,0.,.060]), rotation, release, spacing=.008, speed=.004)
        # end_contact requires the released object itself to be quiet
        # (<=0.02rad/s, <=0.05m/s). A round fruit released on a tray still
        # rolls for a moment, so settle before certifying the release.
        if side=="left":
            # Wait for the measured release condition, not a fixed dwell on
            # every fruit. The final two-second tray quality gate is unchanged.
            for _ in range(40):
                state=self.obj(name);feedback=self.feedback()["contact_execution"]
                quiet=(np.linalg.norm(state["linear_velocity_world_m_s"])<=.02 and
                       np.linalg.norm(state["angular_velocity_world_rad_s"])<=.05)
                if quiet and feedback.get("measured_pad_separation_s",0)>=.05:break
                self.wait(.08)
        else:self.wait_released_payload(release,max_seconds=1.5)
        # 500Hz policy supplies pad-separation, actual support and velocity gates.
        self.call("end_contact", mutating=True)
        self.contract = None
        self.held = None
        exit_pose=None
        here = tcp_pose(self.view().data, arm)[0]
        if label == "oven":
            # Withdraw just until the whole hand clears the cavity mouth.
            # The following door approach replans from there; a fixed 32cm
            # retreat unnecessarily overshoots the door-side route.
            view=self.view();origin=view.data.xpos[oven]
            mouth=geometry_bounds(view.model,view.data,geom,origin,desired_body)[0][0]
            front=max(geometry_bounds(view.model,view.data,g,origin,desired_body)[1][0]
                      for g in range(view.model.ngeom)
                      if view.model.body(int(view.model.geom_bodyid[g])).name.startswith(side+'_umi'))
            distance=max(.025,float(front-mouth+.025))
            self.mark('oven_hand_withdrawal',distance_m=distance)
            exit_pose=(here-desired_body[:,0]*distance,rotation.copy())
            if not defer_oven_exit:self.line(side,*exit_pose)
        elif name.endswith("_container") or (name=='banana' and label=='tray'):
            # Already clear along the measured approach axis. No arbitrary
            # upward detour into a joint limit after a successful release.
            pass
        else:
            self.line(side, here - rotation[:,2]*(.08 if side=="left" else .20), rotation)
        if not devices.supports(name, support_geoms) or devices.touching_pads(name):
            raise ExpertFailure("RELEASED_SUPPORT_NOT_RETAINED")
        self.mark("place_released", target=name, support=support)
        return exit_pose if defer_oven_exit else None


    def wait_payload_quiet(self,names,*,max_seconds):
        """Bounded measured settling replaces unconditional pre-release holds."""
        for _ in range(math.ceil(max_seconds*25)):
            moving=False
            for name in names:
                state=self.obj(name)
                moving|=(np.linalg.norm(state['linear_velocity_world_m_s'])>.02 or
                         np.linalg.norm(state['angular_velocity_world_rad_s'])>.05)
            if not moving:return
            self.wait(.04)


    def wait_released_payload(self,contract,*,max_seconds=1.5):
        """Wait only for the measured end_contact predicates, for every load."""
        for _ in range(math.ceil(max_seconds/.08)+1):
            contact=self.feedback()['contact_execution'];measured=contact.get('measured',{})
            quiet=True
            for name in contract['payload_ids']:
                state=self.obj(name)
                quiet=quiet and (np.linalg.norm(state['linear_velocity_world_m_s'])<=.02 and
                                 np.linalg.norm(state['angular_velocity_world_rad_s'])<=.05 and
                                 measured.get('support',{}).get(name,{}).get('supported',False))
            grasp=measured.get('grasp',{})
            if (quiet and grasp.get('pads_separated',False) and
                contact.get('measured_pad_separation_s',0)>=.05 and
                all(f<.5 for f in grasp.get('pad_normal_forces_n',[1.,1.]))):return
            self.wait(.08)
        raise ExpertFailure('RELEASE_SETTLING_TIMEOUT')


    def peel_release(self, side, name, rotation, contract):
        """Back an open finger off the measured contact before lifting it."""
        arm=self.scene.arms[side]
        geoms=object_geom_ids(self.scene,name)
        direction=np.zeros(3)
        touching=[]
        data=self.scene.data
        for index,contact in enumerate(data.contact):
            a,b=int(contact.geom1),int(contact.geom2)
            if a in arm.pad_geoms and b in geoms:
                sign=1.;pad=a
            elif b in arm.pad_geoms and a in geoms:
                sign=-1.;pad=b
            else:continue
            force=np.empty(6)
            mujoco.mj_contactForce(self.scene.model,data,index,force)
            direction-=sign*np.asarray(contact.frame[:3])*max(0.,float(force[0]))
            touching.append(pad)
        if not touching:return
        direction[2]=0.
        if np.linalg.norm(direction)<1e-6:
            # If the fruit is resting on a horizontal part of the open finger,
            # remove that support sideways instead of dragging it upward.
            view=self.view()
            pad_center=np.mean(view.data.geom_xpos[list(set(touching))],axis=0)
            direction=pad_center-view.data.xpos[self.scene.objects[name]]
            direction[2]=0.
        if np.linalg.norm(direction)<1e-6:
            raise ExpertFailure("RELEASE_PEEL_DIRECTION_UNDEFINED")
        direction/=np.linalg.norm(direction)
        self.mark("release_peel",target=name,direction_world=direction.tolist())
        here=tcp_pose(self.view().data,arm)[0]
        self.line(side,here+direction*.020,rotation,contract,spacing=.002,speed=.002)
        self.wait(.4)


    def _rotation_anchor(self, side, name, desired_body):
        """Try the current carrier centre, then a few nearby raised positions.

        No workspace grid or random search. A detached rigid-payload hypothesis
        checks the robot, carrier and food against the actual door/obstacles.
        Native contact and support still determine physical success at runtime.
        """
        from robot_arm.kitchen.payload_geometry import CarriedGeometry
        view = self.view(); m = view.model; arm = self.scene.arms[side]
        body = self.scene.objects[name]
        root = view.data.xpos[body].copy()
        tcp, tool = tcp_pose(view.data, arm)
        old_body = view.data.xmat[body].reshape(3, 3).copy()
        offset = old_body.T @ (tcp-root); relative = old_body.T @ tool
        a, b = np.zeros(4), np.zeros(4)
        mujoco.mju_mat2Quat(a, old_body.ravel())
        mujoco.mju_mat2Quat(b, np.asarray(desired_body).ravel())
        if a @ b < 0: b *= -1
        payload=(name,name.removesuffix('_container')) if name.endswith('_container') else (name,)
        geometry = CarriedGeometry(view, view.data.qpos, side,payload)
        pairs = np.asarray([p for p in geometry.pairs(tuple(geometry.frames))
                            if not all(int(g) in geometry.geoms for g in p)], dtype=int)
        pads = set(arm.pad_geoms)
        thresholds = np.array([-.003 if any(int(g) in pads for g in p)
                               and any(int(g) in geometry.geoms for g in p) else .001
                               for p in pairs])
        for delta in ([0.,0.,0.],[0.,0.,.06],[-.06,0.,.06],
                      [0.,-.06,.06],[-.12,0.,.06],[-.06,-.06,.10]):
            anchor = root + delta
            scratch = self.view()
            poses = [(tcp + np.asarray(delta)*t, tool) for t in np.linspace(0, 1, 9)[1:]]
            for t in np.linspace(0, 1, 17)[1:]:
                q = (1-t)*a+t*b; q /= np.linalg.norm(q)
                r = np.empty(9); mujoco.mju_quat2Mat(r, q); r = r.reshape(3, 3)
                poses.append((anchor+r@offset, r@relative))
            good = True
            for position, rotation in poses:
                result = solve_ik(scratch, side, position, rotation, max_iterations=400,
                                  position_tolerance=.001, rotation_tolerance=.01)
                if not result.success: good = False; break
                previous = scratch.data.qpos.copy()
                candidate = previous.copy(); candidate[list(arm.qpos)] = result.q
                count = max(1, math.ceil(np.max(np.abs(candidate-previous))/.035))
                if any(np.any(geometry.distances(previous+(candidate-previous)*f, pairs) < thresholds)
                       for f in np.linspace(0, 1, count+1)):
                    good = False; break
                scratch.data.qpos[:] = candidate
            if good: return anchor
        return None


    def orient_payload(self, desired_body):
        side, name = self.held
        view = self.view(); body = self.scene.objects[name]
        current_body = view.data.xmat[body].reshape(3, 3)
        if np.linalg.norm(current_body-np.asarray(desired_body)) < .03:
            return
        root = view.data.xpos[body].copy()
        tcp, rotation = tcp_pose(view.data, self.scene.arms[side])
        anchor = self._rotation_anchor(side, name, desired_body)
        if anchor is None:
            raise ExpertFailure("PAYLOAD_TURN_NO_SIMPLE_CLEAR_ANCHOR")
        self.mark("payload_turn_anchor", target=name, root_world_m=np.asarray(anchor).tolist())
        if np.linalg.norm(anchor-root) > .001:
            self.line(side, tcp+(anchor-root), rotation, ramp=True, speed=.004)
        self._turn_payload_to(side, name, desired_body)


    def align_banana_for_tray(self):
        """Choose a reachable, geometry-checked turn; never rotate live objects."""
        from robot_arm.kitchen.payload_geometry import CarriedGeometry
        # The initial lift may leave the banana's curved tip grazing a nearby
        # apple. Clear that existing contact before testing rotation paths;
        # otherwise every candidate fails at its identical start configuration.
        for attempt in range(4):
            view=self.view();geometry=CarriedGeometry(view,view.data.qpos,'left',('banana',))
            hand={g for g in geometry.robot if view.model.body(int(view.model.geom_bodyid[g])).name.startswith('left_umi')}
            pairs=np.asarray([p for p in geometry.pairs(('banana',))
                if any(int(g) in geometry.geoms for g in p) and
                   not all(int(g) in geometry.geoms for g in p) and
                   not any(int(g) in hand for g in p)],dtype=int).reshape(-1,2)
            minimum=float(geometry.min_distance(view.data.qpos,pairs)) if len(pairs) else 1.
            if minimum>=.001:break
            if attempt==3:raise ExpertFailure('BANANA_TURN_INITIAL_CLEARANCE_NOT_REACHED')
            here,tool=tcp_pose(view.data,view.arms['left'])
            self.mark('banana_turn_clearance_lift',minimum_distance_m=minimum,distance_m=.025)
            self.line('left',here+[0,0,.025],tool,self.contract,speed=.004)
        # A quarter-turn needs more retention than straight fruit transport.
        # Raise commanded grip force, preserving the original contact limits.
        self.grip('left',.05,self.contract,minimum_force=8.)
        view=self.view();frame=view.data.xmat[view.objects['wood_tray']].reshape(3,3).copy()
        body_rotation=view.data.xmat[view.objects['banana']].reshape(3,3)
        # Preserve a washed fruit's inverted face instead of demanding a
        # needless wrist flip. Prefer the +/-tray_Y branch with better tray-carry joint margin.
        arm=view.arms['left'];lower,upper=joint_control_limits(view.model,arm)
        q_cur=view.data.qpos[list(arm.qpos)].copy()
        tcp,old_rot=tcp_pose(view.data,arm)
        tray_center=view.data.geom_xpos[view.model.geom('tray_bottom').id].copy()-frame[:,0]*.11
        ranked=[]
        for desired in banana_tray_rotations(body_rotation,frame):
            if self._rotation_anchor('left','banana',desired) is None:
                continue
            rot_cand=desired@(body_rotation.T@old_rot)
            r_tray=solve_posture_ik(view,'left',tray_center+[0.,0.,.10],rot_cand,
                                    max_iterations=350,position_tolerance=.0015,rotation_tolerance=.01)
            cost=path_kinematic_cost([q_cur,r_tray.q],lower,upper)[0] if r_tray.success else 1e6
            ranked.append((cost,desired))
        ranked.sort(key=lambda item:item[0])
        for _,desired in ranked:
            self.orient_payload(desired)
            axis=frame.T@self.view().data.xmat[view.objects['banana']].reshape(3,3)[:,0]
            self.mark('banana_tray_alignment',long_axis_tray=axis.tolist())
            if abs(axis[1])<.95:raise ExpertFailure('BANANA_TRAY_ALIGNMENT_NOT_REACHED')
            return
        raise ExpertFailure('BANANA_TRAY_TURN_NO_CLEAR_ANCHOR')


    def _turn_payload_to(self, side, name, desired_body, count=17):
        view = self.view()
        root = view.data.xpos[self.scene.objects[name]].copy()
        old_body = view.data.xmat[self.scene.objects[name]].reshape(3, 3).copy()
        tcp, old_tcp = tcp_pose(view.data, self.scene.arms[side])
        offset = old_body.T @ (tcp - root)
        relative = old_body.T @ old_tcp
        a, b = np.zeros(4), np.zeros(4)
        mujoco.mju_mat2Quat(a, old_body.ravel()); mujoco.mju_mat2Quat(b, np.asarray(desired_body).ravel())
        if np.dot(a, b) < 0: b = -b
        self.mark("payload_turn", target=name)
        poses=[]
        for t in np.linspace(0, 1, count)[1:]:
            q = (1 - t) * a + t * b; q /= np.linalg.norm(q)
            r = np.zeros(9); mujoco.mju_quat2Mat(r, q); r = r.reshape(3, 3)
            poses.append((root+r@offset,r@relative))
        # Solve the full rotation from warm-started IK before any live motion.
        # Keep the carrier root stationary instead of stopping at 16 angles.
        if not self.continuous_poses(side,poses,self.contract,speed=.010):
            raise ExpertFailure('PAYLOAD_TURN_IK_FAILED')


    def reference_device(self, name):
        """Only fixed equipment uses recorded geometry; payloads are replanned."""
        inspect(ASSETS)
        if self.held or self.contract: raise ExpertFailure("DEVICE_REQUIRES_FREE_HAND")
        self.mark("device_" + name)
        # Continuous transit: rise to a common safe height at the current XY
        # instead of snapping back to the home joint pose before the replay.
        side = "right" if name != "faucet" else "left"
        if name == "faucet":
            self.faucet_reference()
            return
        metadata=json.loads((ASSETS/"burger_metadata.json").read_text())
        phases=metadata["execution_clock"]["mapped_phases"]
        phase_name={"open":"opening","close":"closing","heat_open":"button"}[name]
        start=0 if name=="open" else next(row["start_tick"] for row in phases if row["name"]==phase_name)
        final_name="reopening" if name=="heat_open" else phase_name
        end=next(row["end_tick"] for row in phases if row["name"]==final_name and row["phase"]=="release")
        rows = [json.loads(line) for line in (ASSETS / "burger_public_calls.jsonl").read_text().splitlines()]
        # Include the recorded approach from its preceding free waypoint at
        # home. Bridging directly to the first acquire pose cuts across the
        # open door instead of following the demonstrated transit.
        if start:
            homes=[]
            for index,row in enumerate(rows[:-1]):
                if row["start_tick"]>=start:break
                if row["method"]!="execute_trajectory" or row["args"].get("contact_contract"):continue
                goal=np.asarray(row["args"]["waypoints"][-1])[8:15]
                if np.max(np.abs(goal-self.home["right"]))<1e-7 and rows[index+1]["method"]=="step":
                    homes.append(rows[index+1]["end_tick"])
            if homes:
                releases=[row["end_tick"] for row in rows if row["method"]=="end_contact" and row["end_tick"]<=start]
                after=max(releases,default=0)
                start=next((tick for tick in homes if tick>=after),homes[-1])
        # Include the source's collision-checked withdrawal to home when one
        # precedes the next contact. Finishing at release beside the door handle
        # leaves no clearance for a new pick's orientation change.
        for index,row in enumerate(rows):
            if row["start_tick"]<end or row["method"]!="execute_trajectory":continue
            if row["args"].get("contact_contract"):break
            goal=np.asarray(row["args"]["waypoints"][-1])[8:15]
            if np.max(np.abs(goal-self.home["right"]))<1e-7:
                following=rows[index+1]
                if following["method"]=="step":end=following["end_tick"]
                break
        self.reference_window(start,end)
        if self.contract: raise ExpertFailure("DEVICE_REFERENCE_ENDED_IN_CONTACT")
        self.mark("device_"+name+"_complete")


    def reference_window(self,start,end):
        chosen=reference_calls_between(start,end)
        bridged=False
        for row in chosen:
            args=copy.deepcopy(row["args"])
            if row["method"] == "execute_trajectory":
                for q in args["waypoints"]: q[:8]=self.platform.controller.reference[:8].tolist()
                first=np.asarray(args["waypoints"][0])
                if not bridged and np.max(np.abs(first[8:15]-self.platform.controller.reference[8:15]))>.01:
                    self.joints("right",first[8:15])
                bridged=True
                self.call("execute_trajectory",args,mutating=True)
                self.contract=args.get("contact_contract")
            elif row["method"] == "step":
                state=self.call("step",args,mutating=True)
                if state["stopped"]:raise ExpertFailure("REFERENCE_DEVICE_STOP: "+str(state["stop_reason"]))
            elif row["method"] == "end_contact":
                self.call("end_contact",mutating=True);self.contract=None


    def faucet_reference(self):
        # Replay the recorded apple wash cycle as-is, including the handle turn.
        # The old code broke at tick 53080 and re-planned the turn with IK because
        # the recorded turn slid >15mm under the relative-motion gate. That gate
        # is now disabled and the re-planned turn lost the handle (GRASP_LOST at
        # 102ms), so reusing the recording is both simpler and more faithful.
        rows=[json.loads(line) for line in (ASSETS/"apple_controls_25hz.jsonl").open()]
        rows=[r for r in rows if 47980 <= r["start_tick"] and r["end_tick"]<=63880]
        contract=None
        acquired=False
        ever_acquired=False
        seen_open=False
        wash_wait_done=False
        cursor=0
        while cursor<len(rows):
            row=rows[cursor]
            q=np.asarray(row["target16"]);q[8:]=self.platform.controller.reference[8:]
            if q[7]>.00001 and contract is None:
                contract={"arm":"left","target":"faucet_handle_geom","phase":"acquire","payload_ids":[],"supports":{}}
            if contract and contract["phase"]=="acquire" and self.feedback()["contact_execution"]["measured_grasp_age_s"]>=.05:
                contract={**contract,"phase":"device"};acquired=True;ever_acquired=True
            if acquired and q[7]<self.platform.controller.reference[7]-.00001 and contract["phase"]=="device":
                contract={**contract,"phase":"release"}
            if contract and contract["phase"]=="release" and q[7]<=.00001 and self.feedback()["contact_execution"]["measured_pad_separation_s"]>=.05:
                self.call("end_contact",mutating=True);contract=None;self.contract=None;acquired=False
                break
            if contract is None and q[7]<=.00001:
                # The reference free approach/withdrawal has hundreds of
                # samples. Following each with joints() introduced a stop at
                # every sample. Keep their joint path and settle only once.
                path=[]
                while cursor<len(rows) and rows[cursor]["target16"][7]<=.00001:
                    path.append(np.asarray(rows[cursor]["target16"][:7],dtype=float))
                    cursor+=1
                funneled = False
                if not ever_acquired and path and getattr(self, "funnel_profile", "none") == "p0":
                    scratch = self.view()
                    scratch.data.qpos[list(scratch.arms["left"].qpos)] = path[-1]
                    mujoco.mj_forward(scratch.model, scratch.data)
                    anchor_pos, anchor_rot = tcp_pose(scratch.data, scratch.arms["left"])
                    funneled = self._funnel_pre_approach(
                        "left", anchor_pos, anchor_rot,
                        local_ranges=((-.028, .028), (-.022, .024), (-.080, -.045)),
                        yaw_deg=6., tilt_deg=4., tag="faucet_pre", target_q=path[-1],
                    )
                if funneled:
                    self.stream_joints("left", [path[-1]])
                else:
                    self.stream_joints("left",path)
                continue
            if contract is None:
                # After release the recorded tail still carries gripper commands;
                # an unguarded sweep is rejected. Hold the gripper at its current
                # value for the withdrawal instead of replaying that channel.
                q[7]=self.platform.controller.reference[7]
            if (not wash_wait_done and contract and contract['phase']=='device'
                    and self.platform.controller.devices.angle('faucet_switch')>=math.radians(40)):
                # Replace only the reference's long ON plateau. Do not shorten
                # approach/grasp confirmation or wait while the water is off.
                end=cursor+1
                while end<len(rows) and np.allclose(rows[end]['target16'][:8],q[:8],atol=1e-10,rtol=0.):
                    end+=1
                if end-cursor>=20:
                    from robot_arm.kitchen.devices import WASH_DURATION_S
                    self.mark('faucet_wash_wait_started',duration_s=WASH_DURATION_S,
                              replaced_reference_seconds=(end-cursor)/25)
                    # The simulated wash timer needs its physical duration.
                    with self.compression_limit(1.):self.wait(WASH_DURATION_S,contract)
                    self.mark('faucet_wash_wait_complete')
                    wash_wait_done=True;seen_open=True;cursor=end
                    continue
            if (contract and contract['phase']=='device'
                    and abs(q[7]-self.platform.controller.reference[7])<1e-10):
                # Stream the demonstrated rotation knots as one route. Short
                # repeated targets were legacy per-angle settling, not useful
                # faucet motion. Long ON plateau is handled above as wash time.
                end=cursor+1
                while end<len(rows) and np.allclose(rows[end]['target16'][:8],q[:8],atol=1e-10,rtol=0.):end+=1
                if end-cursor>=20:
                    if np.max(np.abs(q[:7]-self.platform.controller.reference[:7]))>1e-8:
                        self.joints('left',q[:7],contract,speed=.008)
                    cursor=end;continue
                path=[];end=cursor
                while end<len(rows) and abs(rows[end]['target16'][7]-q[7])<1e-10:
                    row_target=np.asarray(rows[end]['target16'][:8]);last=end+1
                    while last<len(rows) and np.allclose(rows[last]['target16'][:8],row_target,atol=1e-10,rtol=0.):last+=1
                    path.append(row_target[:7].copy())
                    if last-end>=20:break
                    end=last
                if path and end>cursor:
                    self.mark('faucet_turn_stream_started',waypoints=len(path))
                    self.stream_joints('left',path,contract,speed=.008)
                    self.mark('faucet_turn_stream_complete')
                    seen_open|=self.platform.controller.devices.angle('faucet_switch')>=math.radians(40)
                    cursor=end;continue
            self.execute([q],contract)
            if self.platform.controller.devices.angle("faucet_switch")>=math.radians(40):
                seen_open=True
            cursor+=1
        if not ever_acquired:
            raise ExpertFailure("FAUCET_BILATERAL_50MS_MISSING")
        if not seen_open:
            raise ExpertFailure("FAUCET_ACTUAL_ON_THRESHOLD_NOT_REACHED")
        if abs(self.platform.controller.devices.angle("faucet_switch"))>math.radians(5):
            raise ExpertFailure("FAUCET_ACTUAL_OFF_THRESHOLD_NOT_REACHED")


    def turn_faucet(self, goal_angle):
        view=self.view();model=self.scene.model
        body=model.body("faucet_handle").id
        joint=model.joint("faucet_switch").id
        address=int(model.jnt_qposadr[joint])
        tcp,rotation=tcp_pose(view.data,self.scene.arms["left"])
        body_rotation=view.data.xmat[body].reshape(3,3)
        offset=body_rotation.T@(tcp-view.data.xpos[body])
        relative_rotation=body_rotation.T@rotation
        start=float(view.data.qpos[address])
        count=max(1,int(math.ceil(abs(goal_angle-start)/math.radians(1.5))))
        for angle in np.linspace(start,goal_angle,count+1)[1:]:
            scratch=self.view();scratch.data.qpos[address]=angle
            mujoco.mj_forward(model,scratch.data)
            target_rotation=scratch.data.xmat[body].reshape(3,3)
            self.point("left",scratch.data.xpos[body]+target_rotation@offset,
                       target_rotation@relative_rotation)


    def fruit(self, fruit, wash=False,slot=0.):
        # Faster timing destabilized the washed banana's tray placement in the
        # paired seed-1 run. Keep its whole left-arm skill at the proven clock;
        # restore the selected profile before any subsequent right-arm skill.
        profile=getattr(self,'motion_profile','standard')
        if fruit=='banana':self.motion_profile='standard'
        try:return self._fruit(fruit,wash=wash,slot=slot)
        finally:self.motion_profile=profile


    def _fruit(self, fruit, wash=False,slot=0.):
        self.pick("left",fruit)
        if wash:
            self.place("basket")
            self.reference_device("faucet")
            if fruit not in self.platform.controller.devices.cleaned:
                raise ExpertFailure("WASH_EVENT_MISSING")
            self.pick("left",fruit)
        self.place("tray",slot=slot)


    def meal(self, meal, destination="tray", in_oven=False, *, defer_oven_exit=False):
        # Every meal pickup uses the current compiled handle geometry, including
        # in-oven extraction. Fixed nominal-position reference windows are not
        # a planning fallback for randomized meals.
        self.pick("right",meal+"_container",in_oven=in_oven,destination=destination)
        # Tray success constrains footprint/support, not yaw. Avoid an
        # unnecessary half-turn that can slide food off its own carrier.
        return self.place(destination,slot=.11 if destination=="tray" else 0.,defer_oven_exit=defer_oven_exit)


    def dual_points(self, positions, rotation=None, contract=None, transit=False):
        rotation=self.dual_rotation if rotation is None else rotation
        rotations=rotation if isinstance(rotation,dict) else {s:rotation for s in ("left","right")}
        contract = self.contract if contract is None else contract
        view = self.view()
        goals = {}
        for side in ("left", "right"):
            result = solve_posture_ik(view, side, positions[side], rotations[side], max_iterations=500,
                                      position_tolerance=.0002, rotation_tolerance=.003)
            if not result.success:
                arm=self.scene.arms[side];lower,upper=joint_control_limits(self.scene.model,arm)
                rng=np.random.default_rng(47 if side=="left" else 83)
                for seed in [self.home[side]]+[rng.uniform(lower,upper) for _ in range(16)]:
                    scratch=self.view();scratch.data.qpos[list(arm.qpos)]=seed
                    result=solve_ik(scratch,side,positions[side],rotations[side],max_iterations=600,
                                    position_tolerance=.0015,rotation_tolerance=.003)
                    if result.success:break
            if not result.success:
                # A free-space transit pre may sit a couple of mm outside the
                # strict IK envelope with no contact consequence.
                if transit and result.position_error < .003 and result.rotation_error < .010:
                    goals[side] = result.q
                    continue
                raise ExpertFailure(f"DUAL_IK_FAILED_{side}: {positions[side]} error={result.position_error}")
            goals[side] = result.q
        target_view=self.view()
        for side in goals:target_view.data.qpos[list(self.scene.arms[side].qpos)]=goals[side]
        mujoco.mj_forward(self.scene.model,target_view.data)
        target_poses={s:tcp_pose(target_view.data,self.scene.arms[s]) for s in goals}
        for _ in range(600):
            current = self.platform.controller.reference.copy()
            if all(np.max(np.abs(self.scene.data.qpos[list(self.scene.arms[s].qpos)] - goals[s])) < .006 and
                   np.max(np.abs(current[o:o+7]-goals[s])) < 1e-7
                   for o, s in ((0, "left"), (8, "right"))):
                return
            if all(np.max(np.abs(current[o:o+7]-goals[s]))<1e-7 and
                   np.max(np.abs(self.scene.data.qvel[list(self.scene.arms[s].dofs)]))<.01
                   for o,s in ((0,"left"),(8,"right"))):
                measured=self.view();settled=True
                for side in goals:
                    p,r=tcp_pose(measured.data,self.scene.arms[side]);gp,gr=target_poses[side]
                    settled &= np.linalg.norm(p-gp)<=.0015 and math.acos(float(np.clip((np.trace(gr.T@r)-1)/2,-1,1)))<=.02
                if settled:return
            proposed = current.copy()
            peak = max(float(np.max(np.abs(goals[s]-current[o:o+7]))) for o,s in ((0,"left"),(8,"right")))
            # Free-space approach needs a wrist roll of ~3.4rad; the old
            # .004rad/frame cap (600 frames) could not cover it. Keep the slow
            # rate only while a contact contract is active.
            step_limit = .004 if contract is not None else .010
            scale = min(1., step_limit / peak) if peak else 1.
            for offset, side in ((0,"left"),(8,"right")):
                proposed[offset:offset+7] += scale * (goals[side]-current[offset:offset+7])
            target = self.platform.controller.prepare_joint_targets(proposed)
            self.execute([target], contract)
        cur=self.platform.controller.reference.copy()
        for o,s in ((0,"left"),(8,"right")):
            print("DUAL_DEBUG",s,"goal",np.round(goals[s],3).tolist(),
                  "ref",np.round(cur[o:o+7],3).tolist(),
                  "meas",np.round(self.scene.data.qpos[list(self.scene.arms[s].qpos)],3).tolist(),
                  "err",round(float(np.max(np.abs(cur[o:o+7]-goals[s]))),4),flush=True)
        raise ExpertFailure("DUAL_JOINT_TRACKING_BUDGET: "+str(self.stage))


    def dual_line(self, positions, rotation=None, contract=None, transit=False):
        rotation=self.dual_rotation if rotation is None else rotation
        view = self.view()
        start = {s: tcp_pose(view.data,self.scene.arms[s])[0] for s in ("left","right")}
        count = max(1,int(math.ceil(max(np.linalg.norm(np.asarray(positions[s])-start[s]) for s in start)/.008)))
        # Plan the entire dual-arm line first; no settling at each8mm knot.
        rotations=rotation if isinstance(rotation,dict) else {s:rotation for s in start}
        path=[];initial=self.platform.controller.reference.copy();good=True
        for i in range(1,count+1):
            command=initial.copy()
            for offset,side in ((0,'left'),(8,'right')):
                point=start[side]+(np.asarray(positions[side])-start[side])*i/count
                result=solve_posture_ik(view,side,point,rotations[side],max_iterations=500,
                                        position_tolerance=.0002,rotation_tolerance=.003)
                if not result.success:good=False;break
                view.data.qpos[list(view.arms[side].qpos)]=result.q;command[offset:offset+7]=result.q
            if not good:break
            path.append(command)
        if good:
            from .speed import polyline_clock
            points=np.vstack([initial,path]);step=.004 if contract is not None else .010
            costs=np.max(np.abs(np.diff(points,axis=0)),axis=1)/step
            frames=None;targets=None
            for _ in range(12):
                values=polyline_clock(points,costs,frames);previous=initial;prepared=[]
                for value in values:
                    accepted=self.platform.controller.prepare_joint_targets(value,reference=previous)
                    if not np.allclose(accepted,value,atol=1e-9,rtol=0.):break
                    prepared.append(accepted);previous=accepted
                else:targets=prepared;break
                frames=math.ceil(len(values)*1.15)
            if targets is not None:
                self.mark('dual_line_stream',frames=len(targets),waypoints=len(path))
                for first in range(0,len(targets),25):self.execute(targets[first:first+25],contract)
                self.dual_points(positions,rotation,contract,transit)
                return
        self.mark('dual_line_stream_fallback',reason='IK_OR_RATE_LIMIT')
        for i in range(1,count+1):
            self.dual_points({s:start[s]+(np.asarray(positions[s])-start[s])*i/count for s in start},rotation,contract,transit)


    def dual_grip(self, value, contract, force=True):
        # Food shifts the load to one hand; retain a friction margin above
        # the 4N empty-tray setting without changing the contact gates.
        minimum_force=8. if len(contract['payload_ids'])>1 else 4.
        current = self.platform.controller.reference.copy()
        count=220 if (value>0 and force) else max(1,math.ceil(float(np.max(np.abs(current[[7,15]]-value)))/.001))
        for _ in range(count):
            current = current.copy()
            measured=self.feedback()["contact_execution"]["measured"].get("grasp",{}).get("by_arm",{}) if (value>0 and force) else {}
            for offset,side in ((7,"left"),(15,"right")):
                if value>0 and force and min(measured.get(side,{}).get("pad_normal_forces_n",[0.,0.]))>=minimum_force:continue
                delta=.00025 if (value>0 and force) else .001
                current[offset] += float(np.clip(value-current[offset],-delta,delta))
            self.execute([current],contract)
            if value>0 and force:
                grasp=self.feedback()["contact_execution"]["measured"].get("grasp",{})
                if min(grasp.get("pad_normal_forces_n",[0.,0.,0.,0.]))>=minimum_force:
                    self.wait(.16)
                    return
        if value>0 and force:raise ExpertFailure("FOUR_PAD_GRIP_FORCE_NOT_REACHED")


    def center_rim_grips(self, positions):
        """Balance actual pad-mesh gaps in scratch before symmetric closure.

        A tilted gripper's TCP is not the midpoint of the two rim contacts.
        Live moves remain ordinary bounded IK motions with the acquire contract.
        """
        targets={s:np.asarray(p).copy() for s,p in positions.items()}
        geoms=object_geom_ids(self.scene,"wood_tray")
        scratch=mujoco.MjData(self.scene.model)
        corrections={}
        for side in ("left","right"):
            arm=self.scene.arms[side]
            best=None
            for shift in np.linspace(-.006,.006,13):
                position=targets[side]+[0,shift,0]
                rotation=self.dual_rotation[side] if isinstance(self.dual_rotation,dict) else self.dual_rotation
                result=solve_ik(self.view(),side,position,rotation,max_iterations=400,
                                position_tolerance=.0001,rotation_tolerance=.003)
                if not result.success:continue
                mujoco.mj_copyData(scratch,self.scene.model,self.scene.data)
                scratch.qpos[list(arm.qpos)]=result.q
                scratch.qpos[list(arm.fingers)]=.030
                mujoco.mj_forward(self.scene.model,scratch)
                gaps=[min(float(mujoco.mj_geomDistance(self.scene.model,scratch,p,g,.1,None)) for g in geoms) for p in arm.pad_geoms]
                score=abs(gaps[0]-gaps[1])
                if best is None or score<best[0]:best=(score,shift)
            if best is None:raise ExpertFailure("RIM_GAP_CENTERING_IK_FAILED")
            targets[side][1]+=best[1];corrections[side]=float(best[1])
        self.mark("dual_rim_centering",corrections_y_m=corrections)
        return targets


    def deliver(self):
        if self.held or self.contract:raise ExpertFailure("DUAL_TRAY_REQUIRES_EMPTY_HANDS")
        self.mark("dual_tray_approach")
        # User direction: grasp the tray's left/right protruding handles, not
        # the rim. Each handle is a 44x110x32mm bar at x=+-0.27, y=-0.40. A
        # purely vertical grip cannot reach the user table (0.79m extension,
        # DUAL_JOINT_TRACKING_BUDGET); tilt the tool inward 40deg about world Y,
        # keeping the closing axis on the handle's 44mm width.
        # Horizontal approach from outside the tray: tool z points inward
        # (+x left / -x right), jaws close vertically on the bar's 32mm height.
        # Grasping across the 44mm width puts the inner finger into the rim,
        # which sits only 30mm from the handle.
        # Side approach with vertical jaws on the raised bar (36mm). The
        # right forearm needed the microwave moved +x/+y for clearance; that is
        # now geometric (door skill), not a recorded replay.
        view=self.view(); m=view.model
        tray_rot = view.data.xmat[self.scene.objects["wood_tray"]].reshape(3, 3)
        tray_yaw = math.atan2(float(tray_rot[1, 0]), float(tray_rot[0, 0]))
        grips={s:view.data.geom_xpos[m.geom("tray_handle_"+s).id].copy() for s in ("left","right")}
        tray=view.data.xpos[self.scene.objects["wood_tray"]].copy()
        table_id = m.geom("user_table").id
        preview_tray = view.data.geom_xpos[table_id].copy()
        preview_tray[1] = -.77
        preview_tray[2] += m.geom_size[table_id, 2] + .008
        preview_disp = preview_tray - tray
        flat = rz(tray_yaw) @ np.diag([1., -1., -1.])
        # A 4-deg forward wrist pitch about tray X shifts both tall UMI wrists ~1.7cm
        # away from the y=0 shoulder singularity (lifting L_q4/R_q4 off -2.7478 by >65mrad)
        # while keeping the jaw closing axis strictly aligned with tray X and full reach at y=-0.77.
        c4, s4 = math.cos(math.radians(4.)), math.sin(math.radians(4.))
        pitched = rz(tray_yaw) @ np.array([[1., 0., 0.], [0., c4, -s4], [0., s4, c4]]) @ np.diag([1., -1., -1.])
        use_pitched = True
        for s_chk in ("left", "right"):
            chk = self.view()
            chk.data.qpos[list(chk.arms[s_chk].qpos)] = self.home[s_chk]
            mujoco.mj_forward(m, chk.data)
            for pt_chk in (grips[s_chk], grips[s_chk] + preview_disp + [0., 0., .095], grips[s_chk] + preview_disp):
                r_chk = solve_posture_ik(chk, s_chk, pt_chk, pitched, max_iterations=400,
                                         position_tolerance=.0005, rotation_tolerance=.004)
                if not r_chk.success:
                    use_pitched = False; break
                chk.data.qpos[list(chk.arms[s_chk].qpos)] = r_chk.q
                mujoco.mj_forward(m, chk.data)
            if not use_pitched:
                break
        chosen_dual_rot = pitched if use_pitched else flat
        self.dual_rotation={"left":chosen_dual_rot,"right":chosen_dual_rot}
        # Rise clear of the tray, descend to 40mm above each handle under no
        # contract, then take the last 28mm under acquire (30mm local budget).
        # The pads' lower edge sits ~8mm below the TCP, so grasp 12mm above the
        # handle centre; at +5mm the pad edge was 3.1mm inside the handle.
        axis={s:self.dual_rotation[s][:,2] for s in ("left","right")}
        # Arriving from perturbed starts or meal placement can wind the 7-DOF
        # null-space onto a wrist-flipped IK branch (q6 ~ 3.5 rad) that stalls
        # during descent/delivery. Seed the top-of-approach joint goal from
        # home -> handle -> top so both arms always enter on the unobstructed
        # descent/transport branch, then bridge collision-free from current q.
        geometry = self.platform.geometry
        for side in ("right", "left"):
            top_pos = grips[side] - axis[side] * .25
            q_top = None
            scratch = self.view()
            arm = scratch.arms[side]
            scratch.data.qpos[list(arm.qpos)] = self.home[side]
            mujoco.mj_forward(scratch.model, scratch.data)
            r_top = solve_posture_ik(scratch, side, top_pos, self.dual_rotation[side], max_iterations=400,
                                     position_tolerance=.001, rotation_tolerance=.008)
            if r_top.success:
                q_top = r_top.q.copy()
                # Verify top-down descent continuity on this exact branch before adopting q_top.
                scratch.data.qpos[list(arm.qpos)] = q_top
                mujoco.mj_forward(scratch.model, scratch.data)
                for wp in (grips[side] - axis[side] * .16, grips[side] - axis[side] * .020, grips[side]):
                    r_wp = solve_posture_ik(scratch, side, wp, self.dual_rotation[side], max_iterations=400,
                                            position_tolerance=.0005, rotation_tolerance=.005)
                    if not r_wp.success:
                        q_top = None; break
                    scratch.data.qpos[list(arm.qpos)] = r_wp.q
                    mujoco.mj_forward(scratch.model, scratch.data)
            if q_top is not None:
                q0 = self.scene.data.qpos.copy()
                q1 = q0.copy(); q1[list(arm.qpos)] = q_top
                if geometry.certificate(q0, q1, margin=.003)["pass"] and self.door_path_clear(side, q_top):
                    self.stream_joints(side, [q_top], speed=.012)
                    continue
                # Try a 2-leg bridge via raised home-branch midpoint if direct joint line is blocked.
                q_mid = q0.copy(); q_mid[list(arm.qpos)] = self.home[side]
                if (geometry.certificate(q0, q_mid, margin=.003)["pass"]
                        and geometry.certificate(q_mid, q1, margin=.003)["pass"]
                        and self.door_path_clear(side, self.home[side])
                        and self.door_path_clear(side, q_top)):
                    self.stream_joints(side, [self.home[side], q_top], speed=.012)
                    continue
            self.free_pose(side, top_pos, self.dual_rotation[side], home_fallback=True)
        pre_targets = {s: p - axis[s] * .16 for s, p in grips.items()}
        if getattr(self, "funnel_profile", "none") == "p0":
            rng = self._funnel_rng("dual_tray_pre")
            if rng.random() < .75:
                v_check = self.view()
                end_targets = {s: p - axis[s] * .020 for s, p in grips.items()}
                for _ in range(8):
                    perturbed = {}
                    for s, p in grips.items():
                        off_xy = rng.uniform(-.018, .018, size=2)
                        standoff = float(rng.uniform(.13, .18))
                        perturbed[s] = p - axis[s] * standoff + np.array([off_xy[0], off_xy[1], 0.])
                    # Certify branch continuity from current -> perturbed -> pre-close handle descent.
                    scratch = self.view()
                    ok = True
                    for s in ("left", "right"):
                        arm = scratch.arms[s]
                        q_cur = scratch.data.qpos[list(arm.qpos)].copy()
                        r_pre = solve_ik(scratch, s, perturbed[s], self.dual_rotation[s], max_iterations=400,
                                         position_tolerance=.0005, rotation_tolerance=.004)
                        if not r_pre.success or float(np.max(np.abs(r_pre.q - q_cur))) > .55:
                            ok = False; break
                        scratch.data.qpos[list(arm.qpos)] = r_pre.q
                        q_prev = r_pre.q
                        steps = max(4, int(math.ceil(float(np.linalg.norm(end_targets[s] - perturbed[s])) / .016)))
                        for k in range(1, steps + 1):
                            pt = perturbed[s] + (end_targets[s] - perturbed[s]) * (k / steps)
                            r_step = solve_ik(scratch, s, pt, self.dual_rotation[s], max_iterations=350,
                                              position_tolerance=.0002, rotation_tolerance=.003)
                            if not r_step.success or float(np.max(np.abs(r_step.q - q_prev))) > .12:
                                ok = False; break
                            scratch.data.qpos[list(arm.qpos)] = r_step.q
                            q_prev = r_step.q
                        if not ok:
                            break
                    if ok:
                        pre_targets = perturbed
                        self.mark("funnel_dual_pre_approach", targets={s: perturbed[s].tolist() for s in perturbed})
                        break
        self.dual_points(pre_targets,transit=True)
        self.dual_line({s:p-axis[s]*.020 for s,p in grips.items()},transit=True)
        # Pre-close the empty jaws above the bar (guarded stationary sweep, no
        # contact contract). The full 50mm closure against the tray pushed the
        # arm ~14mm and blew the 30mm acquire local-travel budget.
        for _ in range(25):
            if self.platform._arms_settled():break
            self.wait(.04)
        else:raise ExpertFailure('DUAL_PRECLOSE_ARM_SETTLE_TIMEOUT')
        current=self.platform.controller.reference.copy()
        for _ in range(max(1,math.ceil(float(np.max(np.abs(current[[7,15]]-.020)))/.0004))):
            current=current.copy()
            for index in (7,15):current[index]+=float(np.clip(.020-current[index],-.0004,.0004))
            self.call("execute_trajectory",{"waypoints":[current.tolist()],
                "source":"programmatic_validation","guarded_gripper":True},mutating=True)
            state=self.call("step",{"n_substeps":20},mutating=True)
            if state["stopped"]:
                raise ExpertFailure("PRECLOSE_STOP: "+str(state["stop_reason"]))
        payload=['wood_tray']
        supports={'wood_tray':['v3_counter_left','v3_counter_right','v3_counter_front','v3_counter_back','user_table']}
        dev=self.platform.controller.devices
        for fruit in ('apple','pear','banana','tomato'):
            if dev.supports(fruit,['tray_bottom']):
                payload.append(fruit);supports[fruit]=['tray_bottom']
        for meal in ('burger','hotdog'):
            carrier=meal+'_container'
            if dev.supports(carrier,['tray_bottom']):
                payload.extend([carrier,meal]);supports[carrier]=['tray_bottom']
                supports[meal]=[meal+'_plate']
        base={'arm':'both','target':'wood_tray','payload_ids':payload,'supports':supports}
        acquire={**base,"phase":"acquire"}
        self.dual_line({s:p-axis[s]*.000 for s,p in grips.items()},contract=acquire)
        self.dual_grip(.05,acquire)
        if self.feedback()["contact_execution"]["measured_grasp_age_s"] < .05:
            raise ExpertFailure("FOUR_PAD_50MS_GRASP_MISSING")
        carry={**base,"phase":"carry","target_support_transition":True}
        self.mark("dual_tray_lift")
        self.dual_line({s:p+[0,-.035,.095] for s,p in grips.items()},contract=carry)
        table=self.scene.model.geom("user_table").id
        target_tray=self.scene.data.geom_xpos[table].copy()
        target_tray[1]=-.77
        target_tray[2] += self.scene.model.geom_size[table,2]+.008
        self.mark("dual_tray_transport")
        displacement=target_tray-tray
        elevated={s:p+displacement+[0,0,.095] for s,p in grips.items()}
        self.dual_line(elevated,contract=carry)
        landing={s:p+displacement for s,p in grips.items()}
        self.dual_line(landing,contract=carry)
        if not self.platform.controller.devices.supports("wood_tray",["user_table"]):
            raise ExpertFailure("TRAY_TABLE_SUPPORT_MISSING")
        release={**base,"phase":"release","target_support_transition":True}
        self.dual_grip(.002,release,force=False)
        # Open jaws can still graze the handles in place; withdraw 4cm along +Z
        # under the release contract so the pads clear the tray, then certify.
        self.dual_line({s:q+np.array([0.,0.,.04]) for s,q in landing.items()},contract=release)
        for _ in range(20):
            if self.feedback()["contact_execution"]["measured_pad_separation_s"] >= .05: break
            self.wait(.2)
        self.call("end_contact",mutating=True)
        self.contract=None
        self.dual_line({s:p+[0,0,.12] for s,p in landing.items()})
        # Physical 2s for the delivered-tray stability window checked at skill end.
        with self.compression_limit(1.):self.wait(2.)
        if not self.platform.controller.devices.supports("wood_tray",["user_table"]):
            raise ExpertFailure("TRAY_DELIVERY_SUPPORT_NOT_RETAINED")
        self.mark("dual_tray_delivered")


    def door_skill(self, target_angle, *, wait_for_heat=None):
        """Geometric door open/close: grasp the handle, then follow its hinge arc.

        The recorded device calls are joint-space and tied to the original
        microwave/base pose; this skill is computed from the measured handle and
        hinge, so it survives layout and domain randomization.
        """
        view = self.view(); m = view.model
        joint = m.joint("microwave_hinge").id; adr = m.jnt_qposadr[joint]
        start = float(view.data.qpos[adr])
        if abs(start - target_angle) < math.radians(2):
            return
        handle = m.geom("microwave_door_handle").id
        pos = view.data.geom_xpos[handle].copy()
        rot = view.data.geom_xmat[handle].reshape(3, 3).copy()
        # The handle bar is vertical: approach from above with the standard
        # DOWN tool axis, closing along the door's width direction. A horizontal
        # tool axis put the wrist at a joint limit (0.61rad tracking error).
        # 75deg tilted-down grasp (only tilt whose pre and grasp are both
        # reachable from the initial joint state); the TCP then follows the
        # handle's hinge arc with the grasp pose fixed in the handle frame.
        outward = -rot[:, 0].copy(); outward[2] = 0.; outward /= np.linalg.norm(outward)
        close_axis = rot[:, 1].copy(); close_axis[2] = 0.; close_axis /= np.linalg.norm(close_axis)
        tilt = math.radians(90.)
        # Tool +z is the hand's forward: point it into the door (+x_door) and
        # down; the fingers then trail outside and clear the door panel.
        z = -math.cos(tilt) * outward + math.sin(tilt) * np.array([0., 0., -1.]); z /= np.linalg.norm(z)
        x = close_axis - np.dot(close_axis, z) * z; x /= np.linalg.norm(x)
        y = np.cross(z, x); R = np.column_stack([x, y, z])
        self.mark("door_handle_approach",angle_start_rad=start)
        self._funnel_pre_approach(
            "right", pos - z * .028, R,
            local_ranges=((-.024, .024), (-.024, .024), (-.070, -.035)),
            yaw_deg=5., tilt_deg=4., tag="door_handle_pre",
        )
        self.free_pose("right",pos-z*.028,R,home_fallback=True)
        if wait_for_heat is not None:
            # Approach with the door still closed while the oven heats. Do
            # not touch/pull the handle until the actual heat event occurs.
            self.wait_heat_before_open(wait_for_heat)
        base = {"arm": "right", "target": "microwave_door_handle", "payload_ids": [], "supports": {}}
        acquire = {**base, "phase": "acquire"}
        self.point("right", pos, R, acquire)
        self.grip("right", .05, acquire)
        if self.feedback()["contact_execution"]["measured_grasp_age_s"] < .05:
            raise ExpertFailure("DOOR_HANDLE_GRASP_MISSING")
        device = {**base, "phase": "device"}
        view = self.view(); pos = view.data.geom_xpos[handle].copy()
        rot = view.data.geom_xmat[handle].reshape(3, 3).copy()
        tcp, tool = tcp_pose(view.data, self.scene.arms["right"])
        offset = rot.T @ (tcp - pos); relative = rot.T @ tool
        count = max(1, int(math.ceil(abs(target_angle - start) / math.radians(0.5))))
        poses=[];scratch=self.view()
        for angle in np.linspace(start, target_angle, count + 1)[1:]:
            scratch.data.qpos[adr] = angle
            mujoco.mj_forward(m, scratch.data)
            hrot = scratch.data.geom_xmat[handle].reshape(3, 3)
            hpos = scratch.data.geom_xpos[handle]
            poses.append(((hpos + hrot @ offset).copy(),(hrot @ relative).copy()))
        if not self.continuous_poses("right",poses,device,speed=.008 if self.motion_profile=='faster' else .004):
            for position,rotation in poses:self.point("right",position,rotation,device)
        release = {**base, "phase": "release"}
        self.grip("right", 0., release)
        self.wait(.4)
        self.call("end_contact", mutating=True)
        self.contract = None


    def open_door(self, *, wait_for_heat=None):
        # Open to 100deg (the hinge limit) for extra clearance around the oven
        # mouth; 0-100deg was IK-feasible for relative/world/slerp tool modes.
        self.door_skill(math.radians(100),wait_for_heat=wait_for_heat)
        self.wait(.8)
        if self.platform.controller.devices.angle("microwave_hinge") < math.radians(90):
            raise ExpertFailure("DOOR_OPEN_ANGLE_NOT_REACHED")
        # The next geometry planner starts here and includes handle clearance.
        self.save_checkpoint("door_open")


    def close_door(self, *, approach_via=None):
        # Push the panel shut from the outside (user direction): no handle
        # grasp, so the closing does not depend on reaching the open handle.
        self.push_door(0.,approach_via=approach_via)
        self.wait(.8)
        if self.platform.controller.devices.angle("microwave_hinge") > math.radians(5):
            raise ExpertFailure("DOOR_CLOSED_ANGLE_NOT_REACHED")


    def push_door(self, target_angle=0., *, approach_via=None):
        """Close the open door by pressing the outer panel face and following
        the hinge arc; the pads push, no grasp."""
        view = self.view(); m = view.model
        joint = m.joint("microwave_hinge").id; adr = m.jnt_qposadr[joint]
        start = float(view.data.qpos[adr])
        if abs(start - target_angle) < math.radians(2):
            return
        panel = m.geom("microwave_door_panel").id
        door_body = m.body(int(m.geom_bodyid[panel])).id
        half = np.asarray(m.geom_size[panel]); local = np.asarray(m.geom_pos[panel])
        self.mark("door_push_approach", angle_start_rad=start)
        approach_tick=self.platform.controller.tick
        # Push with a side pad while the long fingers point down. A horizontal
        # forward-pointing tool put the wrist into the worktop at this layout.
        # Both 180-deg symmetric downward-finger orientations push identically
        # with an outer side pad; choose the one closest to the current wrist
        # roll (avoiding a ~220-deg R_q7 unwind after R2 meal plating).
        frame_rot = view.data.xmat[door_body].reshape(3,3).copy()
        frame_pos = view.data.xpos[door_body].copy()
        tcp, old_tool = tcp_pose(view.data,self.scene.arms["right"])
        free_edge_sign = 1. if local[1] >= 0. else -1.
        arm_r = self.scene.arms["right"]
        q_cur_r = view.data.qpos[list(arm_r.qpos)].copy()
        lo_r, hi_r = joint_control_limits(m, arm_r)
        r_candidates = (
            (np.diag([1., -1., -1.]),)
            if approach_via is not None
            else (np.diag([1., -1., -1.]), np.diag([-1., 1., -1.]))
        )
        best_push = None
        for r_loc in r_candidates:
            pad_ref = old_tool if r_loc[0, 0] > 0. else (old_tool @ np.diag([-1., -1., 1.]))
            front_c = max(geometry_bounds(m,view.data,g,tcp,pad_ref)[1][0]
                          for g in arm_r.pad_geoms)
            push_loc_c = np.array([local[0]-half[0]-front_c+.002,
                                   local[1]+free_edge_sign*half[1]*.35, local[2]+.040])
            pre_c = frame_pos+frame_rot@(push_loc_c-np.array([.022,0.,0.]))
            r_push_c = frame_rot @ r_loc
            if len(r_candidates) == 1:
                best_push = (0., r_loc, r_push_c, push_loc_c, pre_c)
                break
            dry = self.view()
            r_pre = solve_ik(dry, "right", pre_c, r_push_c,
                             max_iterations=350, position_tolerance=.001, rotation_tolerance=.01)
            if not r_pre.success:
                continue
            dry.data.qpos[list(arm_r.qpos)] = r_pre.q
            arc_qs = [q_cur_r, r_pre.q.copy()]
            arc_ok = True
            for ang in np.linspace(start, target_angle, 9)[1:]:
                dry.data.qpos[adr] = ang
                mujoco.mj_forward(m, dry.data)
                rot_a = dry.data.xmat[door_body].reshape(3, 3)
                pos_a = dry.data.xpos[door_body]
                r_a = solve_ik(dry, "right", pos_a + rot_a @ push_loc_c, rot_a @ r_loc,
                               max_iterations=250, position_tolerance=.001, rotation_tolerance=.01)
                if not r_a.success:
                    arc_ok = False; break
                dry.data.qpos[list(arm_r.qpos)] = r_a.q
                arc_qs.append(r_a.q.copy())
            if not arc_ok:
                continue
            score = path_kinematic_cost(arc_qs, lo_r, hi_r)[0] + .6 * abs(float(r_pre.q[6] - q_cur_r[6]))
            if best_push is None or score < best_push[0]:
                best_push = (score, r_loc, r_push_c, push_loc_c, pre_c)
        if best_push is None:
            R_local = np.diag([1., -1., -1.])
            R_push = frame_rot @ R_local
            front = max(geometry_bounds(m,view.data,g,tcp,old_tool)[1][0]
                        for g in arm_r.pad_geoms)
            push_local = np.array([local[0]-half[0]-front+.002,
                                   local[1]+free_edge_sign*half[1]*.35, local[2]+.040])
            pre = frame_pos+frame_rot@(push_local-np.array([.022,0.,0.]))
        else:
            _, R_local, R_push, push_local, pre = best_push
        if approach_via is None:
            self._funnel_pre_approach(
                "right", pre, R_push,
                local_ranges=((-.060, -.025), (-.028, .028), (-.022, .022)),
                yaw_deg=5., tilt_deg=3., tag="door_push_pre",
            )
        self.free_pose("right",pre,R_push,continuous=True,home_fallback=True,
                       via=[approach_via] if approach_via is not None else ())
        base = {"arm": "right", "target": "microwave_door_handle", "payload_ids": [], "supports": {}}
        device = {**base, "phase": "device"}
        self.mark("door_push", angle_target_rad=target_angle,
                  approach_sim_seconds=(self.platform.controller.tick-approach_tick)/500.)
        self.line("right",frame_pos+frame_rot@push_local,R_push,device,spacing=.004,speed=.004)
        # Stream the hinge arc at 12deg/s rather than stopping to settle at
        # each 0.5deg point. The existing controller still rate-limits every
        # 25Hz command. Only the final endpoint waits for measured tracking.
        arc_tick = self.platform.controller.tick
        count = max(1,math.ceil(abs(target_angle-start)/math.radians(12.)*25))
        scratch = self.view()
        current = self.platform.controller.reference.copy()
        targets = []
        peak_force = [0.]
        right_geoms = {g for g in range(m.ngeom)
                       if m.body(int(m.geom_bodyid[g])).name.startswith("right_")}
        def measure_push(controller):
            for index, contact in enumerate(controller.scene.data.contact):
                pair = {int(contact.geom1),int(contact.geom2)}
                if panel in pair and pair & right_geoms:
                    force = np.zeros(6)
                    mujoco.mj_contactForce(m,controller.scene.data,index,force)
                    peak_force[0] = max(peak_force[0],float(force[0]))
        self.platform.post_step_observers.append(measure_push)
        try:
            for angle in np.linspace(start,target_angle,count+1)[1:]:
                scratch.data.qpos[adr] = angle
                mujoco.mj_forward(m,scratch.data)
                rot = scratch.data.xmat[door_body].reshape(3,3)
                pos = scratch.data.xpos[door_body]
                result = solve_ik(scratch,"right",pos+rot@push_local,rot@R_local,
                                  max_iterations=250,position_tolerance=.001,rotation_tolerance=.01)
                if not result.success:
                    raise ExpertFailure("DOOR_ARC_IK_FAILED")
                proposed = current.copy(); proposed[8:15] = result.q
                current = self.platform.controller.prepare_joint_targets(proposed,reference=current)
                scratch.data.qpos[list(self.scene.arms["right"].qpos)] = current[8:15]
                targets.append(current.copy())
                if len(targets)==10:
                    self.execute(targets,device); targets=[]
            if targets: self.execute(targets,device)
            self.point("right",pos+rot@push_local,rot@R_local,device,speed=.008)
        finally:
            self.platform.post_step_observers.remove(measure_push)
        self.mark("door_push_complete",arc_sim_seconds=(self.platform.controller.tick-arc_tick)/500.,
                  measured_angle_rad=self.platform.controller.devices.angle("microwave_hinge"),
                  peak_panel_contact_n_25hz=peak_force[0])
        self.contract = device
        self.mark("door_push_release")
        release = {**base,"phase":"release"}
        here, tool = tcp_pose(self.view().data,self.scene.arms["right"])
        actual = self.view().data.xmat[door_body].reshape(3,3)
        self.line("right",here-actual[:,0]*.035,tool,release,spacing=.005,speed=.004)
        self.wait(.4)
        self.call("end_contact",mutating=True)
        self.contract = None


    def set_empty_jaws(self, value):
        if self.held or self.contract:
            raise ExpertFailure("EMPTY_JAW_MOTION_REQUIRES_RELEASED_HAND")
        current = self.platform.controller.reference.copy()
        if abs(current[15]-value)<1e-8:return
        for _ in range(25):
            if self.platform._arms_settled():break
            self.wait(.04)
        else:raise ExpertFailure('EMPTY_JAW_ARM_SETTLE_TIMEOUT')
        targets = []
        fast=self.motion_profile=='faster';step=.002 if fast else .0005
        count=max(1,math.ceil(abs(value-current[15])/step))
        for _ in range(count):
            current = current.copy()
            current[15] += np.clip(value-current[15],-step,step)
            targets.append(current.tolist())
        self.call("execute_trajectory",{"waypoints":targets,"source":"programmatic_validation",
                                        "guarded_gripper":True},mutating=True)
        state = self.call("step",{"n_substeps":20*len(targets),'detail':'execution'},mutating=True)
        if state["stopped"]:
            raise ExpertFailure("EMPTY_JAW_MOTION_STOPPED: "+str(state["stop_reason"]))


    def heat_open(self, meal):
        """Press the actual spring button, wait for measured heat, open door."""
        if self.held or self.contract:
            raise ExpertFailure("HEAT_REQUIRES_RELEASED_HAND")
        dev = self.platform.controller.devices
        container = meal+"_container"
        if not dev.meal_ready(container) or dev.angle("microwave_hinge")>math.radians(5):
            raise ExpertFailure("HEAT_REQUIRES_CLOSED_OCCUPIED_OVEN")
        self.mark("button_close_empty_jaws")
        self.set_empty_jaws(.05)
        view = self.view(); m = view.model
        button = m.geom("microwave_start_geom").id
        origin = view.data.geom_xpos[button].copy()
        oven = m.body("microwave").id
        frame = view.data.xmat[oven].reshape(3,3)
        inward = frame[:,0].copy()
        rotation = frame@np.array([[0.,0.,1.],[0.,1.,0.],[-1.,0.,0.]])
        tcp, tool = tcp_pose(view.data,self.scene.arms["right"])
        front = max(geometry_bounds(m,view.data,g,tcp,tool)[1][2]
                    for g in self.scene.arms["right"].pad_geoms)
        face = float(m.geom_size[button][0])
        self.mark("button_approach",position_world_m=origin.tolist())
        device = {"arm":"right","target":"microwave_start_geom","phase":"device",
                  "payload_ids":[],"supports":{}}
        self.press_button_continuously(container,origin,inward,rotation,front+face,device)
        release = {**device,"phase":"release"}
        here, tool = tcp_pose(self.view().data,self.scene.arms["right"])
        self.mark('button_withdraw')
        poses=[(here-inward*distance,tool) for distance in np.linspace(.005,.030,6)]
        if not self.continuous_poses('right',poses,release,speed=.008):
            raise ExpertFailure('BUTTON_WITHDRAW_IK_FAILED')
        self.call("end_contact",mutating=True); self.contract=None
        self.mark("heat_prepare_door")
        self.set_empty_jaws(0.)
        self.open_door(wait_for_heat=container)


    def wait_heat_before_open(self,container):
        """Only the remaining heat time gates handle contact and door motion."""
        started=self.platform.controller.tick;dev=self.platform.controller.devices
        for _ in range(175):
            if container in dev.heated:break
            if dev.heating!=container:raise ExpertFailure('HEAT_ABORTED_BEFORE_DOOR_OPEN')
            self.wait(.04)
        else:raise ExpertFailure('HEAT_COMPLETE_EVENT_MISSING')
        self.mark('heat_ready_at_door',residual_wait_seconds=(self.platform.controller.tick-started)/500.)


    def press_button_continuously(self,container,origin,inward,rotation,offset,device):
        """One clock from free approach into contact; no settling at depth knots."""
        from .meal_geometry import MealGrasp,approach_path
        approach=origin-inward*(offset+.020)
        self._funnel_pre_approach(
            "right", approach, rotation,
            local_ranges=((-.022, .022), (-.024, .024), (-.065, -.035)),
            yaw_deg=5., tilt_deg=4., tag="button_pre",
        )
        goal=MealGrasp('button_approach',approach,rotation,approach,np.empty(7),0.)
        try:path=approach_path(self.view(),goal,'right')
        except ValueError as error:
            # Preserve the existing checked recovery only when the current
            # pose genuinely has no checked approach; no routine home reset.
            self.mark('route_home_fallback',side='right',reason=str(error))
            self.return_home('right');path=approach_path(self.view(),goal,'right')
        switch_after=len(path)-1
        scratch=self.view();arm=scratch.arms['right']
        scratch.data.qpos[list(arm.qpos)]=path[-1]
        for depth in np.linspace(-.020,.006,27)[1:]:
            result=solve_ik(scratch,'right',origin-inward*(offset-depth),rotation,
                            max_iterations=500,position_tolerance=.0002,rotation_tolerance=.003)
            if not result.success:raise ExpertFailure('BUTTON_PRESS_IK_FAILED')
            path.append(result.q.copy());scratch.data.qpos[list(arm.qpos)]=result.q
        targets,split=self.timed_right_targets(path,speed=.008,switch_after=switch_after)
        self.execute_button_targets(targets,split,device,container)


    def execute_button_targets(self,targets,split,device,container):
        """Stop advancing on actual device activation, never on a pose guess."""
        dev=self.platform.controller.devices
        for first in range(0,split,25):self.execute(targets[first:min(first+25,split)])
        self.mark('button_press')
        started=self.platform.controller.tick
        # A short endpoint budget covers the native50ms force/slide debounce,
        # only if the moving press has not already triggered it.
        for target in [*targets[split:],*([targets[-1]]*8)]:
            self.execute([target],device)
            if dev.heating==container or container in dev.heated:
                self.mark('button_activated',press_sim_seconds=(self.platform.controller.tick-started)/500.,
                          measured_slide_m=dev.angle('microwave_start_slide'))
                return
        raise ExpertFailure('BUTTON_PRESS_DID_NOT_START_HEATING')


