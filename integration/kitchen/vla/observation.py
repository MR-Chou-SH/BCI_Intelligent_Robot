"""Measured robot-only proprioception shared by replay and policy execution."""
import numpy as np
from integration.kitchen.data.lerobot_export import pack16

# Pad contact stiffness measured on the actual MJCF (static probe: sweeping the gripper
# tendon target around an apple moves the fingertip gap 3.07 mm per 9.3 N of pad normal
# force). Closed loop is softer than that static probe (~5.7 N/mm, see GapCorrection).
PAD_CONTACT_N_PER_MM = 5.7
TRAINED_LOAD_N = 4.0  # pad normal force of a normal grip at the trained servo gain


def corrected_width(gap_m, pad_n, *, reference_n=TRAINED_LOAD_N, n_per_mm=PAD_CONTACT_N_PER_MM):
    """Re-express a measured fingertip gap at the trained load's pad indentation.

    The training state channel is the measured gap (metres), and the demonstrations were
    recorded at 1 N/mm servo gain, so a clamped fruit reads the same gap in every episode
    (L1 apple: 68.1-68.4 mm over all 3,927 episodes). A stiffer evaluation servo presses
    deeper and reports a smaller gap than the policy ever saw. Adding back the extra
    indentation ``(F - F_trained) / k`` keeps the reported opening on the training scale
    while the physics keeps the firmer grip. A released gripper (no contact) is unchanged,
    and at the trained gain the correction is zero.

    ``k`` is the closed-loop slope, calibrated against the trained-gain run of the same
    seed: x1 carries the apple at 68.5 mm with 4.1 N pads, x3 at 67.4 mm with a 10.8 N
    median (fingertips follow the policy's own squeeze modulation), i.e. 5.7 N/mm.
    """
    extra = max(0., float(pad_n) - reference_n)
    return max(0., float(gap_m) + extra / n_per_mm / 1000.)


class GapCorrection:
    """Per-arm exponential smoothing of the pad load for :func:`corrected_width`.

    Contact forces flicker frame to frame (0.8-22 N within one carry at x3) because the
    policy modulates its own grip, so the correction is applied to a smoothed load.
    """

    def __init__(self, *, tau_frames=5., reference_n=TRAINED_LOAD_N, n_per_mm=PAD_CONTACT_N_PER_MM):
        if tau_frames <= 0:
            raise ValueError('tau_frames must be positive')
        self.alpha = 1. / float(tau_frames)
        self.reference_n, self.n_per_mm = float(reference_n), float(n_per_mm)
        self.load = {}

    def update(self, scene, widths):
        """Return corrected gaps for the measured ``widths`` (metres, left then right)."""
        forces = pad_normal_forces(scene)
        result = []
        for side, width in zip(('left', 'right'), widths):
            previous = self.load.get(side, forces[side])
            self.load[side] = previous + self.alpha * (forces[side] - previous)
            result.append(corrected_width(width, self.load[side], reference_n=self.reference_n,
                                          n_per_mm=self.n_per_mm))
        return result


def pad_normal_forces(scene, sides=('left', 'right')):
    """Summed normal force (N) of every pad of each arm on any other geom."""
    import mujoco
    result = {side: 0. for side in sides}
    data = scene.data
    pads = {side: set(int(i) for i in scene.arms[side].pad_geoms) for side in sides}
    for index in range(data.ncon):
        contact = data.contact[index]
        geom1, geom2 = int(contact.geom1), int(contact.geom2)
        for side, geoms in pads.items():
            if geom1 in geoms or geom2 in geoms:
                wrench = np.zeros(6)
                mujoco.mj_contactForce(scene.model, data, index, wrench)
                result[side] += max(0., float(wrench[0]))
    return result


def robot_state(scene, *, gap_correction=None):
    """Measured 16-D policy state; a ``GapCorrection`` restores the trained gripper scale."""
    import mujoco
    from robot_arm.kitchen.gripper import fingertip_gap
    scratch = mujoco.MjData(scene.model)
    scratch.qpos[:] = scene.data.qpos
    mujoco.mj_kinematics(scene.model, scratch)
    indices = [i for side in ('left', 'right') for i in scene.arms[side].qpos]
    widths = [max(0., fingertip_gap(scene.model, scratch, scene.arms[side])['inner_gap_m'])
              for side in ('left', 'right')]
    if gap_correction is not None:
        widths = gap_correction.update(scene, widths)
    state = pack16(scene.data.qpos[indices], widths)
    if not np.isfinite(state).all():
        raise ValueError('Nonfinite measured robot state')
    return state
