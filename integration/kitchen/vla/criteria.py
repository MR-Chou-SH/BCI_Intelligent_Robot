"""Policy-rollout success and safety criteria, looser than expert-data acceptance.

Expert data were accepted with strict criteria that stay unchanged for collection
and replay (``validation/quality.py``, ``data/speed_stress.Audit``): an object
counts as on the tray only after 2.0 s of being fully still (<= 0.05 m/s,
<= 0.02 rad/s) on the tray bottom and untouched by the pads, and fingers may pass
their soft range by at most 2 mm (0.5 mm x the 4x relaxation).

``'policy'`` criteria judge whether the task was done, not whether a demonstration
is clean enough to train on:

* Placed on the tray: supported by ``tray_bottom``, released (no pad contact) and
  moving <= 0.10 m/s relative to the tray, continuously for 0.5 s. No angular-rate
  limit, so a settling or slowly rolling fruit counts, and a tray carried afterwards
  does not undo the placement. The full-footprint-inside-the-rim and own-carrier
  checks are unchanged.
* Finger soft-limit tolerance 5 mm (10% of the 50 mm finger travel). Measured
  2026-11-17 on seed 100001: pressing an open finger against the apple pushed it
  2.6 mm past its open stop with <= 24 N stop force (gripper actuator rating 40 N),
  recovering after 0.24 s. Contact force limits of the relaxed audit still apply.

Both are simulation evaluation settings, not real FR3/UMI certification.
"""
import numpy as np

from integration.kitchen.validation.quality import ExpertQuality

POLICY = {'name': 'policy', 'tray_hold_s': .5, 'tray_relative_speed_m_s': .10,
          'finger_soft_limit_tolerance_m': .005, 'delivery_hold_s': .5, 'tray_tilt_limit_rad': .1745}
EXPERT = {'name': 'expert', 'tray_hold_s': 2., 'tray_relative_speed_m_s': None,
          'finger_soft_limit_tolerance_m': None, 'delivery_hold_s': 2., 'tray_tilt_limit_rad': .1745}
CRITERIA = {'policy': POLICY, 'expert': EXPERT}


def tray_targets(case):
    """Objects the task places on the tray (L1/L2 fruit, R2/R5 meal carrier)."""
    names = [case.get('fruit')]
    if case.get('meal'):
        names.append(case['meal'] + '_container')
    return tuple(name for name in names if name)


class PolicyQuality(ExpertQuality):
    """ExpertQuality plus a looser ``<object>:tray_placed`` window for tray checks.

    The strict expert windows are still sampled and reported; only ``require`` for
    ``<target>:tray`` is redirected, so ``validation.success`` is reused unchanged.
    """

    def __init__(self, platform, targets, criteria=POLICY):
        self.targets, self.criteria = tuple(targets), dict(criteria)
        super().__init__(platform)

    def sample(self, controller):
        import math
        import mujoco
        super().sample(controller)
        scene, devices = controller.scene, controller.devices
        m, d = scene.model, scene.data
        # ExpertQuality only tracks tilt during phase 'B1'; policy rollouts run under the
        # task's own phase name, so track it here for every task that delivers the tray.
        tray_body = scene.objects['wood_tray']
        tilt = math.acos(float(np.clip(d.xmat[tray_body].reshape(3, 3)[2, 2], -1., 1.)))
        self.tray_tilt_peak = max(self.tray_tilt_peak, tilt)
        tray = np.empty(6)
        mujoco.mj_objectVelocity(m, d, mujoco.mjtObj.mjOBJ_BODY, scene.objects['wood_tray'], tray, 0)
        step = controller.substeps * float(m.opt.timestep)
        for name in self.targets:
            velocity = np.empty(6)
            mujoco.mj_objectVelocity(m, d, mujoco.mjtObj.mjOBJ_BODY, scene.objects[name], velocity, 0)
            placed = (devices.supports(name, ['tray_bottom']) and not devices.touching_pads(name)
                      and np.linalg.norm(velocity[3:] - tray[3:]) <= self.criteria['tray_relative_speed_m_s'])
            self._window(name + ':tray_placed', placed, step)

    def _window(self, key, value, step):
        identity = self.phase + ':' + key
        self.current[identity] = self.current.get(identity, 0.) + step if value else 0.
        self.maximum[identity] = max(self.maximum.get(identity, 0.), self.current[identity])

    def require(self, key, seconds):
        name = key.removesuffix(':tray')
        if key.endswith(':tray') and name in self.targets:
            key, seconds = name + ':tray_placed', self.criteria['tray_hold_s']
        elif key == 'tray:delivered':
            seconds = self.criteria['delivery_hold_s']
        super().require(key, seconds)

    def tilt_ok(self):
        return self.tray_tilt_peak <= self.criteria['tray_tilt_limit_rad']

    def report(self):
        return {**super().report(), 'criteria': self.criteria, 'tray_targets': list(self.targets)}
