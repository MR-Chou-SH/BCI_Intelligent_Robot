"""Motion execution, interpolation and checked local routes."""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import replace
import copy
import json
import math
from pathlib import Path
import time
import hashlib

import mujoco
import numpy as np

from robot_arm.kitchen.control import solve_ik, tcp_pose
_ORIG_SOLVE_IK = solve_ik
from robot_arm.kitchen.registry import geometry_bounds
from robot_arm.kitchen.contact import object_geom_ids
from robot_arm.kitchen.limits import joint_control_limits

from integration.kitchen.planning.common import ExpertFailure, ENABLE_ELBOW_DOOR_CHECK, path_kinematic_cost, solve_posture_ik

class ExpertMotion:
    def motion_speed(self,speed,contract=None):
        from .speed import speed_factor
        active=contract if contract is not None else getattr(self,'contract',None)
        return speed*speed_factor(getattr(self,'motion_profile','standard'),active)

    def call(self, method, args=None, *, mutating=False):
        if time.monotonic() > self.deadline:
            raise ExpertFailure("EXPERT_WALL_BUDGET_EXCEEDED")
        started=time.perf_counter()
        reply = self.client.call(method, args, mutating=mutating)
        if not hasattr(self,'api_wall_seconds'):self.api_wall_seconds={}
        self.api_wall_seconds[method]=self.api_wall_seconds.get(method,0.)+time.perf_counter()-started
        if not reply.get("ok"):
            raise ExpertFailure(f"{self.stage}: {method}: {reply.get('error')}")
        return reply["result"]


    def mark(self, name, **details):
        self.stage = name
        row = {"stage": name, "tick": self.platform.controller.tick, **details}
        self.events.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)


    def save_checkpoint(self, name):
        """Dev-only: persist the full state so iteration can resume here."""
        if not self.write_checkpoints:
            return None
        from integration.kitchen.tools.checkpoint import save
        return save(self, Path("experiments/kitchen_platform_v3/checkpoints") / (name + ".npz"))


    def view(self):
        data = mujoco.MjData(self.scene.model)
        mujoco.mj_copyData(data, self.scene.model, self.scene.data)
        mujoco.mj_forward(self.scene.model, data)
        return replace(self.scene, data=data)


    def obj(self, name):
        return self.call("get_object_states", {"ids": [name]})["objects"][0]


    def feedback(self):
        # Motion callers consume contact/device feedback only. Object queries
        # remain explicit in obj(); avoid measuring all nine unrelated grasps.
        return self.call("get_task_feedback", {"object_ids": []})


    def compress(self, targets, contract=None):
        """Direct-fast mode: time-compress a planned batch like offline retiming.

        The batch is resampled along [reference, targets...] with the same final
        target. Holds are compressed too, like offline retiming; physical device
        timers (wash) opt out with compression_limit(1.), and condition-based
        waits (heating, settling) simply loop longer. Fewer frames are tried only
        while every frame passes the live (relaxed) controller limits, because the
        platform rejects rate-limited batches.
        """
        factor = getattr(self, 'time_compression', 1.)
        target = (contract or {}).get('target')
        factor = min(factor, getattr(self, 'compression_caps', {}).get(target, factor))
        if factor <= 1 or len(targets) < 2:
            return targets
        controller = self.platform.controller
        points = np.vstack([controller.reference, np.asarray(targets, dtype=float)])
        n = len(targets)
        count = math.ceil(n / factor)
        while count < n:
            times = np.linspace(0, n, count + 1)[1:]
            index = np.floor(times).astype(int).clip(max=n - 1)
            u = times - index
            values = points[index] + (points[index + 1] - points[index]) * u[:, None]
            values[-1] = points[-1]
            current = controller.reference.copy()
            for value in values:
                accepted = controller.prepare_joint_targets(value, reference=current)
                if not np.allclose(accepted, value, rtol=0., atol=1e-9):
                    break
                current = accepted
            else:
                return list(values)
            count = min(n, math.ceil(count * 1.12))
        return targets


    @contextmanager
    def compression_limit(self, factor):
        """Temporarily cap direct-fast compression for a delicate manoeuvre."""
        previous = getattr(self, 'time_compression', 1.)
        self.time_compression = min(previous, factor)
        try:
            yield
        finally:
            self.time_compression = previous


    def settle_until(self, condition, *, max_seconds=.4):
        """Direct-fast only: hold while a fast arrival converges to a measured condition."""
        if getattr(self, 'time_compression', 1.) <= 1:
            return
        for _ in range(math.ceil(max_seconds / .04)):
            if condition():
                return
            self.wait(.04)


    def settle_until_supported(self, name, support, *, max_seconds=.4):
        """A fast arrival may still bounce; hold until measured support."""
        devices = self.platform.controller.devices
        supports = support if isinstance(support, (list, tuple)) else [support]
        self.settle_until(lambda: devices.supports(name, supports), max_seconds=max_seconds)


    def execute(self, targets, contract=None):
        targets = self.compress(targets, contract)
        args = {"waypoints": [np.asarray(q).tolist() for q in targets], "source": "programmatic_validation"}
        if contract is not None:
            args["contact_contract"] = contract
        self.call("execute_trajectory", args, mutating=True)
        state = self.call("step", {"n_substeps": len(targets) * 20,'detail':'execution'}, mutating=True)
        if state["stopped"] or state["execution"]["status"] == "FAILED":
            raise ExpertFailure(f"{self.stage}: PHYSICS_STOP: {state['stop_reason']}: {state['execution'].get('reason')}: guard={self.platform.controller.stop_evidence}")
        self.contract = copy.deepcopy(contract)
        return state


    def wait(self, seconds, contract=None):
        contract = self.contract if contract is None else contract
        count = int(math.ceil(seconds * 25))
        while count:
            n = min(10, count)
            self.execute([self.platform.controller.reference.copy()] * n, contract)
            count -= n


    def joints(self, side, goal, contract=None, *, max_frames=600, speed=.008):
        contract = self.contract if contract is None else contract
        speed=self.motion_speed(speed,contract)
        offset = 0 if side == "left" else 8
        arm = self.scene.arms[side]
        goal = np.asarray(goal)
        frames = 0
        goal_view=self.view()
        goal_view.data.qpos[list(arm.qpos)]=goal
        mujoco.mj_forward(self.scene.model,goal_view.data)
        goal_position,goal_rotation=tcp_pose(goal_view.data,arm)
        # The commanded reference is rate/TCP-capped by design, so it need not
        # become exactly equal to the goal. When it stops moving while the
        # measured arm has settled near the goal, accept that as the reached
        # pose instead of burning the whole 600-frame budget (the old rule
        # required reference==goal and failed every faucet/place approach that
        # sat in contact).
        last_reference = None
        stalled = 0
        while frames < max_frames:
            current = self.platform.controller.reference.copy()
            error = np.max(np.abs(self.scene.data.qpos[list(arm.qpos)] - goal))
            if error < .0008 and np.max(np.abs(current[offset:offset+7] - goal)) < 1e-7:
                return
            # A measured near-settle is only a budget guard, never a substitute
            # for the commanded pose. A 1.5mm/0.02rad acceptance left up to
            # 1.5mm uncommanded offset that later preflights rejected at the
            # 2mm ordinary margin, so keep it sub-millimetre.
            if error<.002 and np.max(np.abs(current[offset:offset+7]-goal))<1e-7 and np.max(np.abs(self.scene.data.qvel[list(arm.dofs)]))<.01:
                position,rotation=tcp_pose(self.view().data,arm)
                pe=float(np.linalg.norm(position-goal_position))
                re=math.acos(float(np.clip((np.trace(goal_rotation.T@rotation)-1)/2,-1,1)))
                if pe<=.0004 and re<=.005:
                    self.events.append({"stage":"measured_tracking_settled","tick":self.platform.controller.tick,
                                        "position_error_m":pe,"rotation_error_rad":re})
                    return
            unchanged = last_reference is not None and np.max(np.abs(current-last_reference)) < 1e-9
            stalled = stalled + 1 if unchanged else 0
            # Direct-fast may accept a settled stall after 40/factor frames; a
            # still-moving arm keeps waiting to the original 40-frame failure.
            if stalled >= math.ceil(40 / max(1., getattr(self, 'time_compression', 1.))):
                speed_now = float(np.max(np.abs(self.scene.data.qvel[list(arm.dofs)])))
                if error < .025 and speed_now < .01:
                    position,rotation=tcp_pose(self.view().data,arm)
                    pe=float(np.linalg.norm(position-goal_position))
                    re=math.acos(float(np.clip((np.trace(goal_rotation.T@rotation)-1)/2,-1,1)))
                    self.events.append({"stage":"measured_stall_settled","tick":self.platform.controller.tick,
                                        "joint_error_rad":float(error),"position_error_m":pe,
                                        "rotation_error_rad":re,"frames_without_reference_change":stalled})
                    return
                if stalled >= 40:
                    raise ExpertFailure(f"JOINT_TRACKING_STALLED: {self.stage}: joint_error={error:.6f} speed={speed_now:.6f}")
            last_reference = current.copy()
            targets = []
            for _ in range(8):
                proposed = current.copy()
                difference = goal - current[offset:offset+7]
                peak = float(np.max(np.abs(difference)))
                proposed[offset:offset+7] += difference * min(1., speed / peak) if peak else difference
                current = self.platform.controller.prepare_joint_targets(proposed, reference=current)
                targets.append(current.copy())
                if np.max(np.abs(current[offset:offset+7] - goal)) < 1e-8:
                    break
            self.execute(targets, contract)
            frames += len(targets)
        # Joint limit reached (reference clamped) but the end effector is at the
        # commanded pose: accept and let the segment's outcome checks decide.
        position,rotation=tcp_pose(self.view().data,arm)
        position_error=float(np.linalg.norm(position-goal_position))
        rotation_error=math.acos(float(np.clip((np.trace(goal_rotation.T@rotation)-1)/2,-1,1)))
        if position_error<=.05 and rotation_error<=.10:
            self.events.append({"stage":"budget_settled","tick":self.platform.controller.tick,
                                "position_error_m":position_error,"rotation_error_rad":rotation_error,
                                "joint_error_rad":float(error)})
            return
        raise ExpertFailure(f"JOINT_TRACKING_BUDGET: {self.stage}; measured_error={error:.6f}; reference_error={float(np.max(np.abs(self.platform.controller.reference[offset:offset+7]-goal))):.6f}")


    def point(self, side, position, rotation, contract=None, *, tolerance=.0002, speed=.008, transit=False):
        view = self.view()
        # Transit points have no contact requirement; the free corridor can sit
        # a couple of mm / 0.3deg outside the wrist's exact-strict envelope.
        # Grasp and placement points keep the strict tolerance.
        rtol = .010 if transit else .003
        ptol = .002 if transit else max(tolerance, .0015)
        result = solve_ik(view, side, np.asarray(position), np.asarray(rotation), max_iterations=400,
                          position_tolerance=tolerance, rotation_tolerance=rtol)
        if not result.success:
            result=solve_ik(view,side,np.asarray(position),np.asarray(rotation),max_iterations=700,
                            position_tolerance=ptol,rotation_tolerance=rtol)
        if not result.success:
            # Deterministic high-level seed search, reusing the same IK and
            # original rectangular joint domain. No live joint writes.
            arm=self.scene.arms[side];lower,upper=joint_control_limits(self.scene.model,arm)
            seed=int.from_bytes(hashlib.sha256(np.asarray(position).tobytes()+np.asarray(rotation).tobytes()+side.encode()).digest()[:8],"little")
            rng=np.random.default_rng(seed)
            seeds=[self.home[side]]+[rng.uniform(lower,upper) for _ in range(16)]
            for attempt,qseed in enumerate(seeds):
                alternative=self.view();alternative.data.qpos[list(arm.qpos)]=qseed
                result=solve_ik(alternative,side,np.asarray(position),np.asarray(rotation),max_iterations=600,
                                position_tolerance=ptol,rotation_tolerance=rtol)
                if result.success:
                    self.events.append({"stage":"ik_seed_search","attempt":attempt,"tick":self.platform.controller.tick,
                                        "position_error_m":result.position_error,"rotation_error_rad":result.rotation_error})
                    break
        if not result.success:
            # A free-space transit may sit a few mm outside the strict IK
            # envelope; accept it there and let the next segment refine.
            if transit and result.position_error < .010 and result.rotation_error < .020:
                self.events.append({"stage":"transit_ik_accepted","tick":self.platform.controller.tick,
                                    "position_error_m":float(result.position_error),
                                    "rotation_error_rad":float(result.rotation_error)})
                self.joints(side, result.q, contract, speed=speed)
                return
            raise ExpertFailure(f"{self.stage}: IK_FAILED {np.asarray(position).tolist()} errors={result.position_error},{result.rotation_error}")
        try:
            if ENABLE_ELBOW_DOOR_CHECK and contract is None and self.contract is None and not self.door_path_clear(side,result.q):
                raise ExpertFailure("MOTION_NOT_CERTIFIED: planned elbow path crosses open door")
            self.joints(side, result.q, contract, speed=speed)
        except ExpertFailure as error:
            # A valid IK solution may put an elbow through an open door. Search
            # another branch only for free motion, and certify its whole path
            # before moving. Never recover from a live physics stop this way.
            if contract is not None or self.contract is not None or self.platform.controller.stopped or "MOTION_NOT_CERTIFIED" not in str(error):
                raise
            arm=self.scene.arms[side];lower,upper=joint_control_limits(self.scene.model,arm)
            rng=np.random.default_rng(92025)
            for attempt in range(16):
                alternative=self.view();alternative.data.qpos[list(arm.qpos)]=rng.uniform(lower,upper)
                candidate=solve_ik(alternative,side,np.asarray(position),np.asarray(rotation),max_iterations=600,
                    position_tolerance=max(tolerance,.0015),rotation_tolerance=.003)
                if not candidate.success:continue
                q0=self.scene.data.qpos.copy();q1=q0.copy();q1[list(arm.qpos)]=candidate.q
                if not self.platform.geometry.certificate(q0,q1)["pass"]:continue
                if not self.door_path_clear(side,candidate.q):continue
                self.mark("free_ik_reroute",side=side,attempt=attempt)
                self.joints(side,candidate.q,speed=speed,max_frames=1800)
                break
            else:raise ExpertFailure("COLLISION_FREE_IK_BRANCH_NOT_FOUND: "+str(error)) from error
        self.last_target_position = np.asarray(position).copy()


    def door_path_clear(self,side,goal):
        if side!="right" or self.platform.controller.devices.angle("microwave_hinge")<math.radians(60):return True
        geometry=self.platform.geometry;m=self.scene.model
        door={m.geom("microwave_door_panel").id, m.geom("microwave_door_handle").id}
        pairs=np.asarray([p for p in geometry.pairs()
                          if any(g in door for g in p) and any(g in geometry.robot for g in p)],dtype=int)
        q0=self.scene.data.qpos.copy();q1=q0.copy();q1[list(self.scene.arms[side].qpos)]=goal
        # Plan a positive clearance around the compliant open door. The
        # ordinary -3mm gate is insufficient to prevent a 15N elbow contact.
        return geometry.certificate(q0,q1,pairs=pairs,margin=.004)["pass"]


    def stream_joints(self, side, path, contract=None, *, speed=.008):
        """Keep moving through intermediate goals; settle only at the endpoint."""
        if not path:return
        contract = self.contract if contract is None else contract
        if side=="left":
            targets,_,_=self.smooth_targets(side,path,speed=speed,contract=contract)
            self.execute_smooth(side,targets,contract,speed=speed)
            return
        if getattr(self,'motion_profile','standard')=='faster':
            targets=self.timed_right_targets(path,contract,speed=speed)
            self.execute_smooth(side,targets,contract,speed=speed)
            return
        contract = self.contract if contract is None else contract
        offset = 0 if side == "left" else 8
        current = self.platform.controller.reference.copy()
        suffix = np.zeros(len(path)+1)
        for i in range(len(path)-2,-1,-1):
            suffix[i+1] = suffix[i+2] + float(np.max(np.abs(path[i+1]-path[i])))
        targets=[]; frames=0; started=self.platform.controller.tick
        for i,goal in enumerate(path):
            while True:
                difference=goal-current[offset:offset+7]
                peak=float(np.max(np.abs(difference)))
                if peak<1e-8:break
                # One acceleration/deceleration envelope for the whole route,
                # rather than restarting at every Cartesian sample.
                step=min(self.motion_speed(speed,contract),.001+.0005*frames,max(.001,math.sqrt(.001*(peak+suffix[i+1]))))
                proposed=current.copy()
                proposed[offset:offset+7]+=difference*min(1.,step/peak)
                accepted=self.platform.controller.prepare_joint_targets(proposed,reference=current)
                if np.max(np.abs(accepted-current))<1e-12 or frames>=6000:
                    raise ExpertFailure("CONTINUOUS_ROUTE_BUDGET: "+self.stage)
                current=accepted;targets.append(current.copy());frames+=1
                if len(targets)==8:
                    self.execute(targets,contract);targets=[]
        if targets:self.execute(targets,contract)
        self.joints(side,path[-1],contract,speed=speed)
        self.events.append({"stage":"motion_stream","side":side,"tick":self.platform.controller.tick,
                            "start_tick":started,"waypoints":len(path),"frames":frames})


    def timed_right_targets(self,path,contract=None,*,speed=.008,switch_after=None):
        """Pre-time the complete right route, preserving certified joint edges."""
        from .speed import polyline_clock,speed_factor
        initial=self.platform.controller.reference.copy()
        points=np.vstack([initial[8:15],path]);view=self.view();arm=view.arms['right']
        active=contract if contract is not None else self.contract
        factor=speed_factor(self.motion_profile,active)
        phase=(active or {}).get('phase');protected=phase in ('acquire','release','device')
        nominal=speed if protected else max(speed,.012 if phase=='carry' else .016)
        joint_rate=self.motion_speed(nominal,active)
        linear_step=(.075 if protected else min(.115,.09*factor))/25
        angular_step=(.6 if protected else .45 if phase=='carry' else .75)*factor/25
        positions=[];rotations=[]
        for q in points:
            view.data.qpos[list(arm.qpos)]=q;mujoco.mj_kinematics(view.model,view.data)
            p,r=tcp_pose(view.data,arm);positions.append(p.copy());rotations.append(r.copy())
        costs=[]
        for i in range(len(points)-1):
            angle=math.acos(float(np.clip((np.trace(rotations[i].T@rotations[i+1])-1)/2,-1,1)))
            jr,lr,ar=joint_rate,linear_step,angular_step
            if switch_after is not None:
                distance=float(np.linalg.norm(positions[i]-positions[-1]))
                blend=float(np.clip((distance-.025)/.06,0.,1.))
                if i>switch_after:blend=0.
                jr=min(jr,.006+(jr-.006)*blend)
                lr=min(lr,(.035+(.115-.035)*blend)/25)
                ar=min(ar,(.35+(.75-.35)*blend)/25)
            costs.append(max(float(np.max(np.abs(points[i+1]-points[i])))/jr,
                             float(np.linalg.norm(positions[i+1]-positions[i]))/lr,angle/ar))
        frames=None
        for _ in range(12):
            values,clock,knots=polyline_clock(points,costs,frames,with_clock=True)
            if len(values)>6000:raise ExpertFailure('RIGHT_ROUTE_FRAME_LIMIT')
            current=initial.copy();targets=[]
            for q in values:
                proposed=current.copy();proposed[8:15]=q
                accepted=self.platform.controller.prepare_joint_targets(proposed,reference=current)
                if not np.allclose(accepted,proposed,atol=1e-9,rtol=0.):break
                current=accepted;targets.append(current.copy())
            else:
                if switch_after is not None:
                    return targets,int(np.searchsorted(clock,knots[switch_after+1],side='left'))
                return targets
            frames=math.ceil(len(values)*1.12)
        raise ExpertFailure('RIGHT_ROUTE_RATE_LIMIT')


    def meal_grasp_route(self,approach,point,rotation,acquire):
        """One preplanned approach/contact clock; switch contract without stopping."""
        view=self.view();arm=view.arms['right'];view.data.qpos[list(arm.qpos)]=approach[-1]
        mujoco.mj_forward(view.model,view.data)
        start=tcp_pose(view.data,arm)[0];boundary=np.asarray(point)-rotation[:,2]*.025
        poses=[];split_node=None
        for end in (boundary,np.asarray(point)):
            count=max(1,math.ceil(np.linalg.norm(end-start)/.02))
            poses.extend(start+(end-start)*t for t in np.linspace(0,1,count+1)[1:])
            if split_node is None:split_node=len(approach)+len(poses)-1
            start=end
        path=[np.asarray(q).copy() for q in approach]
        geometry=self.platform.geometry;pairs=geometry.pairs()
        for position in poses:
            result=solve_posture_ik(view,'right',position,rotation,max_iterations=500,
                                    position_tolerance=.0002,rotation_tolerance=.003)
            if not result.success:
                result=solve_posture_ik(view,'right',position,rotation,max_iterations=700,
                                        position_tolerance=.0015,rotation_tolerance=.003)
            if not result.success:return False
            previous=view.data.qpos.copy();candidate=previous.copy();candidate[list(arm.qpos)]=result.q
            count=max(1,math.ceil(np.max(np.abs(candidate-previous))/.035))
            if any(geometry.min_distance(previous+(candidate-previous)*t,pairs)<.001
                   for t in np.linspace(0,1,count+1)):return False
            view.data.qpos[:]=candidate;path.append(result.q.copy())
        targets,split=self.timed_right_targets(path,self.contract,speed=.012,switch_after=split_node)
        self.mark('meal_grasp_route_started',target=acquire['target'],frames=len(targets),contact_start_frame=split)
        self.execute_smooth('right',targets,self.contract,speed=.012,acquire=acquire,split=split)
        self.mark('meal_grasp_route_complete',target=acquire['target'])
        return True


    def smooth_targets(self,side,path,*,speed,contract=None):
        from .curved_motion import joint_spline
        requested=self.motion_speed(speed,contract)
        optimize=requested>speed+1e-12
        offset=0 if side=='left' else 8
        initial=self.platform.controller.reference.copy()
        points=[initial[offset:offset+7].copy(),*path]
        def sample(frames):
            values,parameters,knots=joint_spline(points,requested,frames)
            if len(values)>6000:raise ValueError('SMOOTH_ROUTE_FRAME_LIMIT')
            targets=[];current=initial.copy()
            for value in values:
                proposed=current.copy();proposed[offset:offset+7]=value
                accepted=self.platform.controller.prepare_joint_targets(proposed,reference=current)
                if not np.allclose(accepted,proposed,atol=1e-9,rtol=0.):return None,len(values)
                targets.append(accepted);current=accepted
            return (targets,parameters,knots),len(values)
        frames=None;too_short=0
        for _ in range(12 if optimize else 8):
            result,count=sample(frames)
            if result is not None:
                if not optimize or not too_short:return result
                # A coarse 40% stretch can make a requested faster path slower.
                # Refine only the clock; keep geometry, endpoint and limits.
                longest=count;best=result
                while longest-too_short>max(2,math.ceil(longest*.01)):
                    trial=(longest+too_short)//2;candidate,_=sample(trial)
                    if candidate is None:too_short=trial
                    else:longest=trial;best=candidate
                return best
            too_short=count
            frames=int(math.ceil(count*(1.2 if optimize else 1.4)))
        raise ValueError('SMOOTH_ROUTE_RATE_LIMIT')


    def execute_smooth(self,side,targets,contract=None,*,speed=.008,acquire=None,split=None):
        started=self.platform.controller.tick
        batch=25 if getattr(self,'motion_profile','standard')=='faster' else 8
        for first in range(0,len(targets),batch):
            last=min(first+batch,len(targets))
            if split is not None and first<split<last:
                self.execute(targets[first:split],contract)
                self.execute(targets[split:last],acquire)
            else:self.execute(targets[first:last],acquire if split is not None and first>=split else contract)
        final=targets[-1][:7] if side=="left" else targets[-1][8:15]
        self.joints(side,final,acquire if acquire is not None else contract,speed=speed)
        self.events.append({"stage":"motion_stream","side":side,"tick":self.platform.controller.tick,
                            "start_tick":started,"frames":len(targets),"interpolation":"C1_Hermite_global_clock"})


    def select_fruit_curve(self,candidates,*,mode,target,payload=(),support=None,acquire=None):
        """Evaluate multiple (position, rotation) candidates and execute the lowest-cost checked curve."""
        from .curved_motion import curve_candidates
        view=self.view();arm=view.arms["left"];q0=view.data.qpos.copy()
        lower,upper=joint_control_limits(view.model,arm)
        best=None
        for position,rotation in candidates:
            for path,index,clearance,details in curve_candidates(view,"left",position,rotation,
                    mode=mode,payload=payload,target=target if acquire else None,support=support):
                try:targets,parameters,knots=self.smooth_targets("left",path[1:],speed=.008)
                except ValueError:continue
                threshold=knots[min(index,len(knots)-1)]
                minimum=1.;good=True
                for command,parameter in zip(targets,parameters):
                    q=q0.copy();q[list(arm.qpos)]=command[:7]
                    distance=clearance(q,parameter>=threshold)
                    minimum=min(minimum,distance)
                    if distance<.001:good=False;break
                if not good:continue
                cost,_,_,_=path_kinematic_cost([q0[list(arm.qpos)],*[c[:7] for c in targets]],lower,upper)
                if best is None or cost<best[0]:
                    best=(cost,np.asarray(position).copy(),np.asarray(rotation).copy(),targets,parameters,threshold,details,minimum)
                break
        if best is None:
            return None
        _,pos_win,rot_win,targets,parameters,threshold,details,minimum=best
        split=int(np.searchsorted(parameters,threshold)) if acquire else None
        self.mark("fruit_curve_started",target=target,**details,minimum_retimed_m=minimum)
        self.execute_smooth("left",targets,self.contract,speed=.008,acquire=acquire,split=split)
        self.last_fruit_curve_endpoint=pos_win.copy()
        self.mark("fruit_curve_complete",target=target,mode=mode)
        return pos_win,rot_win


    def fruit_curve(self,position,rotation,*,mode,target,payload=(),support=None,acquire=None,escape_lifts=2):
        from .curved_motion import curve_candidates
        view=self.view();arm=view.arms["left"];q0=view.data.qpos.copy()
        failures=[]
        for path,index,clearance,details in curve_candidates(view,"left",position,rotation,
                mode=mode,payload=payload,target=target if acquire else None,support=support,diagnostics=failures):
            try:targets,parameters,knots=self.smooth_targets("left",path[1:],speed=.008)
            except ValueError:continue
            threshold=knots[min(index,len(knots)-1)]
            minimum=1.;good=True
            for command,parameter in zip(targets,parameters):
                q=q0.copy();q[list(arm.qpos)]=command[:7]
                distance=clearance(q,parameter>=threshold)
                minimum=min(minimum,distance)
                if distance<.001:good=False;break
            if not good:
                failures.append({"reason":"retimed_clearance","distance_m":minimum})
                continue
            split=int(np.searchsorted(parameters,threshold)) if acquire else None
            self.mark("fruit_curve_started",target=target,**details,minimum_retimed_m=minimum)
            self.execute_smooth("left",targets,self.contract,speed=.008,acquire=acquire,split=split)
            self.last_fruit_curve_endpoint=np.asarray(position).copy()
            self.mark("fruit_curve_complete",target=target,mode=mode)
            return True
        blocked_start=(failures and all(f.get("reason")=="clearance" and f.get("index")==1 for f in failures))
        if payload and blocked_start and escape_lifts:
            # A curved banana can still graze its neighbour after a 60mm
            # lift. Clear that measured start contact, then retry a curve;
            # never replace the full transfer by a high rectangular route.
            self.mark("fruit_clearance_lift",target=target,reason=failures[0],distance_m=.025)
            before=self.view();here,_=tcp_pose(before.data,before.arms["left"])
            desired_xy=(np.asarray(position)+before.data.xpos[before.objects[target]]-here)[:2]
            self.line("left",here+[0,0,.025],rotation,self.contract,speed=.004)
            from .curved_motion import placement_tcp_goal
            updated=placement_tcp_goal(self.view(),"left",target,support,desired_xy)
            return self.fruit_curve(updated,rotation,mode=mode,target=target,payload=payload,
                                    support=support,acquire=acquire,escape_lifts=escape_lifts-1)
        self.mark("fruit_curve_unavailable",target=target,mode=mode,failures=failures)
        return False


    def meal_place_curve(self,position,rotation,name,support):
        """Geometry-checked carrier/food curve instead of orthogonal tray legs."""
        from .curved_motion import curve_candidates
        view=self.view();check=self.view();arm=view.arms['right'];base=view.data.qpos.copy()
        payload=(name,name.removesuffix('_container'));failures=[]
        for path,_,clearance,details in curve_candidates(view,'right',position,rotation,
                mode='carry',payload=payload,support=support,diagnostics=failures):
            targets=self.timed_right_targets(path[1:],self.contract,speed=.008)
            good=True;minimum=1.
            for target in targets:
                q=base.copy();q[list(arm.qpos)]=target[8:15]
                check.data.qpos[:]=q;mujoco.mj_kinematics(check.model,check.data)
                near=np.linalg.norm(tcp_pose(check.data,arm)[0]-position)<.018
                distance=clearance(q,near);minimum=min(minimum,distance)
                if distance<.001:good=False;break
            if not good:continue
            self.mark('meal_place_curve_started',target=name,minimum_retimed_m=minimum,**details)
            self.execute_smooth('right',targets,self.contract,speed=.008)
            self.mark('meal_place_curve_complete',target=name)
            return True
        self.mark('meal_place_curve_unavailable',target=name,failures=failures)
        return False


    def continuous_poses(self, side, poses, contract=None, *, speed=.008):
        """Warm-start posture-regularized IK before executing any part of the route."""
        view=self.view();arm=view.arms[side];path=[]
        ik_fn = solve_posture_ik if (solve_ik is _ORIG_SOLVE_IK and hasattr(view, 'model')) else solve_ik
        for position,rotation in poses:
            result=ik_fn(view,side,np.asarray(position),rotation,max_iterations=400,
                         position_tolerance=.0002,rotation_tolerance=.003)
            if not result.success:
                result=ik_fn(view,side,np.asarray(position),rotation,max_iterations=700,
                             position_tolerance=.0015,rotation_tolerance=.003)
            if not result.success:return False
            path.append(result.q.copy());view.data.qpos[list(arm.qpos)]=result.q
        self.stream_joints(side,path,contract,speed=speed)
        return True


    def line(self, side, position, rotation, contract=None, spacing=.015, ramp=False, speed=.008, transit=False):
        start = tcp_pose(self.view().data, self.scene.arms[side])[0]
        end = np.asarray(position)
        count = max(1, int(np.ceil(np.linalg.norm(end - start) / spacing)))
        phase=(contract or self.contract or {}).get("phase")
        continuous=(side=='left' and phase!='acquire') or (
            side=='right' and phase in ('release','device')) or (
            getattr(self,'motion_profile','standard')=='faster' and phase in (None,'carry'))
        if continuous and np.linalg.norm(end-start)>(.005 if phase in ('release','device') else .035):
            poses=[(start+(end-start)*i/count,rotation) for i in range(1,count+1)]
            if self.continuous_poses(side,poses,contract,speed=speed):return
        for i in range(1, count + 1):
            # A carried object behaves like a pendulum on its pinch grip. A
            # full-speed first waypoint impulses it into >4rad/s; ramp the first
            # three waypoints instead of relying on a post-hoc settle.
            step = (.002 if i == 1 else .004 if i == 2 else .006 if i == 3 else speed) if ramp else speed
            self.point(side, start + (end - start) * i / count, rotation, contract, speed=step, transit=transit)


    def grip(self, side, value, contract, *, minimum_force=None):
        offset = 7 if side == "left" else 15
        current = self.platform.controller.reference.copy()
        if value > current[offset] + .00001:
            # Acquire only the measured force needed for retention. Do not
            # squeeze every object to one geometry-independent closed width.
            for _ in range(200):
                current=current.copy()
                step=.0008 if (getattr(self,'motion_profile','standard')=='faster'
                    and contract['target'].endswith('_container')) else .0004
                current[offset] += float(np.clip(value-current[offset],-step,step))
                self.execute([current],contract)
                grasp=self.feedback()["contact_execution"]["measured"].get("grasp",{})
                target_force={"hotdog_container":8.,"tomato":8.,"pear":4.,"banana":4.,
                              "microwave_door_handle":8.}.get(
                    contract["target"],6. if contract["target"].endswith("_container") else 2.)
                if contract["target"]=="pear" and "pear" in self.platform.controller.devices.cleaned:
                    target_force=8.
                if minimum_force is not None:target_force=max(target_force,minimum_force)
                # Direct-fast transport accelerates loads ~16x; hold them firmer.
                if getattr(self,'direct_grip_force',None):target_force=max(target_force,self.direct_grip_force)
                enough=min(grasp.get("pad_normal_forces_n",[0.,0.])) >= target_force
                # The raised burger bar needs the full bounded tendon command
                # used by the reference, rather than stopping at first 6N contact.
                if contract["target"].endswith("_container"):enough &= current[offset]>=value-1e-8
                if enough:
                    self.wait(.16)
                    return
            raise ExpertFailure("CONTACT_FORCE_TARGET_NOT_REACHED")
        targets = []
        for _ in range(max(1,int(math.ceil(abs(value-current[offset])/.001)))):
            current = current.copy()
            current[offset] += float(np.clip(value - current[offset], -.001, .001))
            targets.append(current)
        for start in range(0, len(targets), 8):
            self.execute(targets[start:start+8], contract)


    def free_contract(self, side, name, phase):
        from robot_arm.kitchen.contact_v4 import BASKET_SUPPORT_GEOMS
        payload = [name]
        supports = {name: ["v3_counter_left", "v3_counter_right", "v3_counter_front", "v3_counter_back",
                           *BASKET_SUPPORT_GEOMS, "tray_bottom", "microwave_bottom", "user_table"]}
        if name.endswith("_container"):
            food = name.removesuffix("_container")
            payload.append(food)
            supports[food] = [food + "_plate"]
        return {"arm": side, "target": name, "phase": phase, "payload_ids": payload, "supports": supports,
                **({"target_support_transition": True} if phase in ("carry", "release") else {})}


    def balanced_grasp_point(self, side, name, position, rotation):
        """Centre the two actual pad gaps before touching a thin curved object."""
        arm=self.scene.arms[side]
        geoms=object_geom_ids(self.scene,name)
        scratch=mujoco.MjData(self.scene.model)
        best=None
        # A single-sided push on the banana's curved surface can lift it before
        # both pads meet. Use mesh distances, not the object's root as midpoint.
        for shift in np.linspace(-.006,.006,25):
            point=np.asarray(position)+rotation[:,0]*shift
            result=solve_ik(self.view(),side,point,rotation,max_iterations=400,
                            position_tolerance=.0001,rotation_tolerance=.003)
            if not result.success:continue
            mujoco.mj_copyData(scratch,self.scene.model,self.scene.data)
            scratch.qpos[list(arm.qpos)]=result.q
            scratch.qpos[list(arm.fingers)]=.027
            mujoco.mj_forward(self.scene.model,scratch)
            gaps=[min(float(mujoco.mj_geomDistance(self.scene.model,scratch,p,g,.1,None))
                      for g in geoms) for p in arm.pad_geoms]
            score=abs(gaps[0]-gaps[1])
            if best is None or score<best[0]:best=(score,shift,point)
        if best is None:raise ExpertFailure("GRASP_CENTRING_IK_FAILED")
        self.events.append({"stage":"grasp_gap_centering","tick":self.platform.controller.tick,
                            "shift_m":float(best[1]),"gap_difference_m":float(best[0])})
        return best[2]


    def return_home(self, side, *, check_path=True):
        if self.held or self.contract:
            raise ExpertFailure("CANNOT_HOME_WITH_ACTIVE_CONTACT")
        self.mark("return_home", side=side)
        # An oven withdrawal and home can be individually valid while the
        # joint interpolation cuts through the open panel. Exclude invariant
        # opposing-pad self-contact when empty jaws are closed for button pressing.
        arm = self.scene.arms[side]
        geometry = self.platform.geometry
        finger_bodies = {int(self.scene.model.geom_bodyid[g]) for g in arm.pad_geoms}
        pads = {g for g in geometry.active if int(self.scene.model.geom_bodyid[g]) in finger_bodies}
        pairs = np.asarray([p for p in geometry.pairs()
                            if not all(int(g) in pads for g in p)], dtype=int)
        q0 = self.scene.data.qpos.copy(); q1 = q0.copy()
        q1[list(arm.qpos)] = self.home[side]
        if check_path and not geometry.certificate(q0,q1,pairs=pairs,margin=.001)["pass"]:
            view = self.view(); view.data.qpos[:] = q1
            mujoco.mj_forward(view.model,view.data)
            position, rotation = tcp_pose(view.data,arm)
            self.free_pose(side,position,rotation)
            q0 = self.scene.data.qpos.copy()
            if not geometry.certificate(q0,q1,pairs=pairs,margin=.001)["pass"]:
                # Same home TCP pose can have another redundant elbow branch.
                return
        self.joints(side, self.home[side])


    def free_pose(self, side, position, rotation, *, continuous=True, home_fallback=False, via=()):
        """Direct Cartesian route or two raised doglegs, with sampled clearance."""
        from .meal_geometry import MealGrasp,approach_path
        if via:
            # Plan every leg on detached data, then apply one route clock. No
            # live movement or intermediate settling at the oven-exit pose.
            scratch=self.view();path=[];arm=scratch.arms[side]
            try:
                for point,tool in [*via,(position,rotation)]:
                    goal=MealGrasp('free_via',np.asarray(point),np.asarray(tool),
                                   np.asarray(point),np.empty(7),0.)
                    leg=approach_path(scratch,goal,side);path.extend(leg)
                    scratch.data.qpos[list(arm.qpos)]=leg[-1]
                    mujoco.mj_forward(scratch.model,scratch.data)
            except ValueError as error:
                # Clear the oven before a possible home-route fallback; never
                # attempt a direct home motion from inside the cavity.
                self.mark('route_via_fallback',side=side,reason=str(error))
                for point,tool in via:self.line(side,point,tool)
                return self.free_pose(side,position,rotation,continuous=continuous,home_fallback=home_fallback)
            self.mark('free_via_started',side=side,via_points=len(via))
            self.stream_joints(side,path,speed=.008)
            self.mark('free_via_complete',side=side)
            return
        goal = MealGrasp("free_pose",np.asarray(position),np.asarray(rotation),
                         np.asarray(position),np.empty(7),0.)
        try: path = approach_path(self.view(),goal,side)
        except ValueError as error:
            if not home_fallback:raise ExpertFailure(str(error)) from error
            self.mark("route_home_fallback",side=side,reason=str(error))
            self.return_home(side)
            try:path=approach_path(self.view(),goal,side)
            except ValueError as retry_error:raise ExpertFailure(str(retry_error)) from retry_error
        if not continuous:
            for joints in path: self.joints(side,joints,speed=.004)
            return
        self.stream_joints(side,path,speed=.008)


    def clear_left_corridor(self):
        """Clear both fingers and the elbow from the right placement corridor."""
        from .meal_geometry import MealGrasp,approach_path
        if self.held or self.contract:raise ExpertFailure("CLEARANCE_REQUIRES_FREE_HAND")
        view=self.view();arm=view.arms["left"]
        here,rotation=tcp_pose(view.data,arm)
        tray=view.objects["wood_tray"];origin=view.data.xpos[tray]
        frame=view.data.xmat[tray].reshape(3,3)
        edge=geometry_bounds(view.model,view.data,view.model.geom("tray_bottom").id,origin,frame)[0][0]
        hand=[g for g in self.platform.geometry.robot
              if view.model.body(int(view.model.geom_bodyid[g])).name.startswith("left_umi")]
        left=[g for g in self.platform.geometry.robot
              if view.model.body(int(view.model.geom_bodyid[g])).name.startswith(("left_fr3","left_umi"))]
        # A clear TCP alone can leave link3/5 across the tray centreline,
        # especially after a washed pear selects a different elbow branch.
        # Keep the complete parked arm 60mm left of that centreline.
        def arm_edge(data):
            return max(geometry_bounds(view.model,data,g,origin,frame)[1][0] for g in left)
        candidates = [(distance, 0., 0., False) for distance in (.12, .18, .24, .30, .36, .42, .48)]
        if getattr(self, "funnel_profile", "none") == "p0" and hasattr(self, "_funnel_rng"):
            rng = self._funnel_rng("left_corridor")
            if rng.random() < .75:
                perturbed = [
                    (float(rng.uniform(.28, .44)), float(rng.uniform(-.045, .045)), float(rng.uniform(-.025, .045)), True)
                    for _ in range(4)
                ]
                candidates = perturbed + candidates
        for distance, dy_off, dz_off, is_funnel in candidates:
            position = here - frame[:, 0] * distance + frame[:, 1] * dy_off + np.array([0., 0., dz_off])
            result=solve_ik(view,"left",position,rotation,max_iterations=400,
                            position_tolerance=.001,rotation_tolerance=.01)
            if not result.success:continue
            scratch=self.view();scratch.data.qpos[list(arm.qpos)]=result.q
            mujoco.mj_forward(scratch.model,scratch.data)
            if max(geometry_bounds(scratch.model,scratch.data,g,origin,frame)[1][0] for g in hand)>edge-.06:continue
            if arm_edge(scratch.data)>-.06:continue
            goal=MealGrasp("left_corridor",position,rotation,position,np.empty(7),0.)
            try:path=approach_path(self.view(),goal,"left")
            except ValueError:continue
            # Always certify the actual final elbow branch returned by approach_path
            # (it may differ from the single-point solve_ik branch checked above).
            end=self.view();end.data.qpos[list(arm.qpos)]=path[-1]
            mujoco.mj_forward(end.model,end.data)
            if arm_edge(end.data)>-.07:continue
            self.stream_joints("left",path)
            if arm_edge(self.scene.data)>-.055:
                live=self.scene.data
                raise ExpertFailure("LEFT_ARM_CORRIDOR_NOT_CLEAR: "+json.dumps({"route":"local","distance_m":distance,
                    "planned_edge_m":round(float(arm_edge(scratch.data)),4),"measured_edge_m":round(float(arm_edge(live)),4),
                    "joint_tracking_error_rad":round(float(np.max(np.abs(live.qpos[list(arm.qpos)]-self.platform.controller.reference[:7]))),4),
                    "path_end_error_rad":round(float(np.max(np.abs(self.platform.controller.reference[:7]-np.asarray(path[-1])[:7]))),4),
                    "joint_speed_rad_s":round(float(np.max(np.abs(live.qvel[list(arm.dofs)]))),4)}))
            self.mark("left_corridor_cleared",distance_m=distance,route="funnel" if is_funnel else "local",
                      offset_yz_m=[dy_off,dz_off],arm_edge_m=float(arm_edge(self.scene.data)))
            return
        self.mark("route_home_fallback",side="left",reason="NO_LOCAL_TRAY_CLEARANCE_ROUTE")
        self.return_home("left")
        if arm_edge(self.scene.data)>-.055:raise ExpertFailure("LEFT_ARM_CORRIDOR_NOT_CLEAR")


