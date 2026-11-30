"""One-way ("ratchet") pad friction for policy evaluation.

Wanted behaviour: friction that *carries* an object upward is strong, friction that
*drags* it downward is weak -- a held fruit cannot slip out of the fingers under its
weight, but a finger sliding down over a fruit (or pressing on it) slides off instead
of shoving it.

MuJoCo's friction cone is symmetric, so this is approximated per control frame
(25 Hz) from the measured contacts of the previous frame. For each hand, the
vertical component of the friction (tangential) force its pads exert on carried
objects decides the next frame's pad friction:

* upward   (> +threshold, the pads are carrying the object)   -> ``lift``
* downward (< -threshold, the pads drag / press the object down) -> ``press``
* otherwise (no contact, horizontal squeeze, below threshold)  -> ``base``

``base`` restores the exact training contact model (pad 0.9, priority 0). MuJoCo
combines two geoms of equal priority with the element-wise MAXIMUM friction, so a
higher ``lift`` value works directly; a ``press`` value below the object's own
friction (0.8) only takes effect if the pads outrank it, so the pads get a higher
``geom_priority`` only while pressing. Pad contacts with handles (friction up to 1.6)
are therefore unchanged in ``base`` and ``lift``.

Changes are in memory, after the scene identity check: recorded datasets and their
compiled-model hashes are untouched. This is a simulation-evaluation aid, not a model
of real finger pads.
"""
import numpy as np

DEFAULTS = {'lift': 3.0, 'press': 0.3, 'base': 0.9, 'threshold_n': 0.3}


class PadFrictionSchedule:
    PRESS_PRIORITY = 1

    def __init__(self, scene, object_geoms, *, lift=3.0, press=0.3, base=0.9, threshold_n=0.3):
        for name, value in (('lift', lift), ('press', press), ('base', base)):
            if not 0. <= value <= 10.:
                raise ValueError(f'{name} friction must be in [0, 10]')
        if not 0. <= threshold_n <= 50.:
            raise ValueError('threshold_n must be in [0, 50] N')
        self.scene = scene
        self.values = {'lift': float(lift), 'press': float(press), 'base': float(base)}
        self.threshold_n = float(threshold_n)
        self.pads = {side: tuple(int(g) for g in arm.pad_geoms) for side, arm in scene.arms.items()}
        self.objects = {}
        for name, geoms in object_geoms.items():
            for geom in geoms:
                self.objects[int(geom)] = name
        self.counts = {'lift': 0, 'press': 0, 'base': 0}
        self.peak_lift_n = 0.
        self.last = {}
        self._set({side: 'base' for side in self.pads})

    def vertical_friction(self):
        """Per hand: vertical friction force (N, +up) its pads exert on carried objects."""
        import mujoco
        m, d = self.scene.model, self.scene.data
        result = {side: 0. for side in self.pads}
        wrench = np.zeros(6)
        for i in range(d.ncon):
            contact = d.contact[i]
            a, b = int(contact.geom1), int(contact.geom2)
            for side, pads in self.pads.items():
                if a in pads and b in self.objects:
                    sign = 1.   # force on geom2 (the object) = frame.T @ f
                elif b in pads and a in self.objects:
                    sign = -1.  # the object is geom1: opposite reaction
                else:
                    continue
                mujoco.mj_contactForce(m, d, i, wrench)
                frame = np.asarray(contact.frame).reshape(3, 3)
                tangential = frame[1:].T @ wrench[1:3]  # friction part only, world frame
                result[side] += sign * float(tangential[2])
        return result

    def _set(self, modes):
        model = self.scene.model
        for side, mode in modes.items():
            pads = list(self.pads[side])
            model.geom_friction[pads, 0] = self.values[mode]
            model.geom_priority[pads] = self.PRESS_PRIORITY if mode == 'press' else 0

    def update(self):
        """Choose each hand's pad friction for the coming control frame."""
        forces = self.vertical_friction()
        modes = {}
        for side, force in forces.items():
            if force > self.threshold_n:
                mode = 'lift'
            elif force < -self.threshold_n:
                mode = 'press'
            else:
                mode = 'base'
            modes[side] = mode
            self.counts[mode] += 1
            self.peak_lift_n = max(self.peak_lift_n, force)
        self._set(modes)
        self.last = {side: {'mode': modes[side], 'vertical_friction_n': round(forces[side], 4),
                            'friction': self.values[modes[side]]} for side in self.pads}
        return self.last

    def report(self):
        total = max(1, sum(self.counts.values()))
        return {'schema': 'kitchen_pad_friction_ratchet_v1', 'values': self.values,
                'threshold_n': self.threshold_n, 'press_priority': self.PRESS_PRIORITY,
                'hand_frames': dict(self.counts),
                'share': {k: round(v / total, 3) for k, v in self.counts.items()},
                'peak_upward_friction_on_objects_n': round(self.peak_lift_n, 3),
                'limit': 'symmetric friction cone switched at 25 Hz from the previous frame; not a directional surface'}
