"""Task preparation, state-dependent skill selection and composition."""
from __future__ import annotations
import math



from integration.kitchen.planning.common import ExpertFailure

# Fruit always uses the left half of the tray (tray local -X, the left arm's
# side) and meals the right half, so one fine instruction means one placement.
FRUIT_TRAY_SLOT = -.11


def preparation_is_initial_settle(case):
    """True when ``prepare`` only runs the one-second initial settle.

    Those tasks start from the plain research initialization, so
    ``reset(seed)`` followed by 500 substeps reproduces the recorded initial
    state bit for bit. Policy evaluation may therefore use fresh seeds for
    them; tasks whose preparation moves objects or the door may not.
    """
    task = "R2" if case["task"] == "D03" else case["task"]
    return task not in ("R1", "R2", "R3", "R4", "B1")


class TaskExecution:
    def prepare(self, case):
        task,fruit,meal=case["task"],case["fruit"],case["meal"]
        if task=="D03":task="R2"
        self.mark("initial_settle")
        self.wait(1.)
        if task in ("R1","R2","R4") or task=="R3" and case["initial_occupancy"]!="empty":
            self.open_door()
        if task in ("R2","R4") or task=="R3" and case["initial_occupancy"]!="empty":
            self.meal(meal,"oven")
        # R3 is a closed-door opening task, including an empty oven. The
        # layout's current default is 100deg open, so prepare it explicitly.
        # R2 ("retrieve the heated meal") closes, heats until the green lamp is
        # steady ON, and opens the door so atomic R2 matches the exact Markov
        # visual/arm state of R2 inside C04/C07/D08/D09 (never dark-lamp extraction).
        if task in ("R2", "R3", "R4"):
            self.close_door()
        if task == "R2":
            self.heat_open(meal)
        if task=="B1" and (fruit or meal):
            # Loaded delivery: place the tray load with the same placements as
            # the composites (unrecorded, like the oven preparation), then
            # start the recorded delivery from home as the empty-tray B1 does.
            if fruit:
                self.fruit(fruit,slot=FRUIT_TRAY_SLOT)
                if meal:self.clear_left_corridor()
            if meal:
                self.meal(meal)
                self.return_home("right")
            self.return_home("left")
        self.mark("preparation_complete")


    def skill(self, name, case, quality):
        from integration.kitchen.validation.success import validate_skill
        fruit,meal=case["fruit"],case["meal"]
        quality.start(name)
        self.mark("skill_started",skill=name)
        if name in ("L1","L2"):
            self.fruit(fruit,wash=name=="L2",slot=FRUIT_TRAY_SLOT)
            self.settle_quality(quality,fruit+":tray")
        elif name=="R1":
            exit_pose=self.meal(meal,"oven",defer_oven_exit=True)
            self.close_door(approach_via=exit_pose)
        elif name=="R2":
            self.meal(meal,in_oven=True);self.close_door()
            self.settle_quality(quality,meal+"_container:tray")
        elif name=="R3":self.open_door()
        elif name=="R4":self.heat_open(meal)
        elif name=="R5":
            self.meal(meal);self.settle_quality(quality,meal+"_container:tray")
        elif name=="B1":self.deliver()
        else:raise ExpertFailure("UNKNOWN_EXPERT_SKILL: "+name)
        validate_skill(quality,name,case)
        self.mark("skill_qualified",skill=name)


    def settle_quality(self,quality,key,max_seconds=30.):
        for _ in range(int(math.ceil(max_seconds/.4))):
            if quality.current.get(quality.phase+":"+key,0.)>=2.-1e-9:return
            self.wait(.4)
        raise ExpertFailure("SETTLING_WINDOW_TIMEOUT: "+key)


    def heat_meal(self, case, quality):
        # State-dependent high-level chain; device operations are chosen from
        # measured door/occupancy/heat state, never the planned target state.
        meal=case["meal"];dev=self.platform.controller.devices
        if not dev.meal_ready(meal+"_container"):
            if dev.angle("microwave_hinge")<math.radians(70):self.skill("R3",case,quality)
            self.skill("R1",case,quality)
        if meal+"_container" not in dev.heated:
            if dev.angle("microwave_hinge")>math.radians(5):self.close_door()
            self.skill("R4",case,quality)
        elif dev.angle("microwave_hinge")<math.radians(70):self.skill("R3",case,quality)
        self.skill("R2",case,quality)


    def run_case(self, case, quality):
        from integration.kitchen.tasks.catalog import ATOMIC,chain
        task=case["task"]
        if task in ATOMIC:
            self.mark('language_stage_started',skill=task)
            self.skill(task,case,quality)
        else:
            skills = chain(case)
            for index, skill in enumerate(skills):
                self.mark('language_stage_started',skill=skill)
                if index and skills[index-1] in ("L1", "L2") and skill!="B1":
                    # Releasing fruit leaves the long left gripper above the
                    # tray, inside the right forearm's placement corridor.
                    # Leave that corridor before planning the next skill.
                    # Direct delivery has its own checked two-arm approach;
                    # it does not need the right-only meal placement corridor.
                    # The retreat opens the next language stage: the fruit
                    # stage then ends at the settled placement exactly like
                    # atomic L1/L2, and the visible left arm above the tray
                    # tells the meal stage to clear it first.
                    self.mark("composite_left_clearance", fruit=case["fruit"])
                    self.clear_left_corridor()
                    self.settle_quality(quality,case["fruit"]+":tray")
                    quality.tray_object(case["fruit"])
                if skill=="heat_meal_state_dependent":self.heat_meal(case,quality)
                else:self.skill(skill,case,quality)
        # Later skills must not undo earlier subgoals in a composite.
        from integration.kitchen.validation.success import validate_final
        if case["fruit"]:self.settle_quality(quality,case["fruit"]+":tray")
        validate_final(quality,case)
