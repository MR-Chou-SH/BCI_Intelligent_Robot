"""Execution-side motion limits matching how the demonstration was collected.

The learning data is never modified here: recorded actions stay absolute joint
targets and replay/export/training clip nothing. This module only reproduces,
while a policy is executed in MuJoCo, the private controller limits that were
active when the source trajectory was recorded (4x for adaptive/direct-fast
batches, 1x for ordinary experts).

The scale is carried from the sealed collection report into
``kitchen_export.json``, then into ``kitchen_policy.json`` of a checkpoint, so a
policy is never executed under limits different from its training data.
"""
from pathlib import Path

# Device geometries the relaxed collection trials whitelist for intentional
# contact; policy execution must classify the same contacts identically.
DEVICE_GEOMS = ('faucet_handle_geom', 'microwave_door_handle', 'microwave_start_geom')


def source_scale(report):
    """Controller limit scale of the data described by a sealed report.

    ``DIRECT_FAST`` and adaptive ``OPTIMIZED`` samples were recorded on a 4x
    relaxed private controller. An adaptive ``ORIGINAL_FALLBACK`` is the native
    1x backup, and ``continuous``/legacy samples use the default limits.
    """
    post = report.get('postprocessing') or {}
    status = post.get('status')
    if status == 'DIRECT_FAST':
        scale = float((report.get('direct_fast') or {}).get('time_compression', 4.))
        return scale if 1. <= scale <= 4. else 1.
    if status == 'OPTIMIZED' and (post.get('settings') or {}).get('mode') == 'adaptive':
        return 4.
    return 1.


def scale_for(report_path):
    """Read a sealed report and return its scale without importing MuJoCo."""
    import json
    return source_scale(json.loads(Path(report_path).read_text()))


def apply(controller, scale):
    """Relax one private controller; returns the same limit dictionary as collection.

    Uses the collection implementation so joint/TCP/jaw scaling can never drift
    from the data. Never touches global controller defaults.
    """
    from integration.kitchen.data.speed_stress import relax
    scale = float(scale)
    limits = relax(controller, scale)
    if scale > 1.:
        for name in DEVICE_GEOMS:
            controller.contact_guard.allow_device_contact(name)
    return limits


def filter_violations(violations, limits, model=None):
    """Re-threshold ContactGuard findings with the collection-time limits.

    The guard keeps its conservative hard-coded thresholds; a policy trained on
    4x data may legitimately produce contacts/TCP speeds the guard still flags.
    At scale 1 this is an exact no-op.
    """
    kept = []
    for violation in violations:
        if 'normal_force_n' in violation:
            intentional = violation.get('limit_n') == 40.
            threshold = limits['intentional_force_n'] if intentional else limits['ordinary_force_n']
            if violation['normal_force_n'] <= threshold:
                continue
            if threshold != violation.get('limit_n'):
                violation = {**violation, 'original_limit_n': violation['limit_n'], 'limit_n': threshold}
        elif violation.get('kind') == 'tcp_speed':
            if violation['speed_m_s'] <= limits['measured_tcp_m_s']:
                continue
        elif violation.get('kind') == 'finger_joint_limit' and model is not None:
            import mujoco
            joint = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, violation['joint'])
            if joint >= 0 and 'q_m' in violation:
                low, high = model.jnt_range[joint]
                tolerance = limits['finger_soft_limit_tolerance_m']
                if low-tolerance <= violation['q_m'] <= high+tolerance:
                    continue
        elif violation.get('kind') == 'jaw_transmission':
            state = violation.get('constraint') or {}
            if state.get('active') and abs(state.get('residual_m', 0.)) <= limits['jaw_coupling_residual_m']:
                continue
        kept.append(violation)
    return kept
