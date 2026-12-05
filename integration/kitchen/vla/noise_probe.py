"""Bounded SmolVLA noise investigation, using separate simulation/model processes.

snapshot: verified expert replay -> held-out RGB/proprioception snapshots.
sample: same snapshots -> explicit flow noise -> raw chunks and kinematic checks.
rollout: the ordinary real-time policy runner, with controlled prompts/noise.
No expert actions are substituted for learned actions during policy rollouts.
"""
import argparse
import json
from pathlib import Path
import numpy as np

from .protocol import PolicyClient, rgb_encode

PROMPTS = {
    'apple': 'Place the apple directly on the serving tray.',
    'red_ball': 'Pick up the dark red round object next to the pear on the left and place it on the orange serving tray.',
    'hold': 'Keep the robot still. Do not pick up any object.',
}
JOINTS = np.r_[0:7, 8:15]


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def kinematic_path(scene, qpos, actions):
    """FK of raw requested joint targets, without claiming dynamic feasibility."""
    import mujoco
    from robot_arm.kitchen.control import tcp_pose
    scratch = mujoco.MjData(scene.model)
    scratch.qpos[:] = qpos
    result = []
    for action in actions:
        for offset, side in ((0, 'left'), (8, 'right')):
            scratch.qpos[list(scene.arms[side].qpos)] = action[offset:offset+7]
        mujoco.mj_kinematics(scene.model, scratch)
        result.append(tcp_pose(scratch, scene.arms['left'])[0].copy())
    return np.asarray(result)


def snapshot(trajectory, output, rig):
    from integration.kitchen.data.lerobot_export import policy_episode
    from integration.kitchen.data.replay import verify, _write_png
    from .images import CameraRig, camera_rig
    from .observation import robot_state
    ep = policy_episode(trajectory)
    output.mkdir(parents=True, exist_ok=False)
    indices = [0, len(ep['action'])//4, len(ep['action'])//2]
    receipt = {'trajectory': str(trajectory.resolve()), 'source_sha256': ep['source_sha256'],
               'camera_rig': camera_rig(rig), 'snapshots': []}
    camera = None

    def observe(scene, controller, index):
        nonlocal camera
        if index not in indices:
            return
        if camera is None:
            camera = CameraRig(scene, rig, devices=controller.devices)
            receipt['scene_layout'] = scene.layout_id
        images = camera.render_all()
        reference = ep['action'][np.minimum(np.arange(index, index+50), len(ep['action'])-1)]
        arrays = {'state': robot_state(scene), 'qpos': scene.data.qpos.copy(),
                  'reference_action': reference,
                  'reference_tcp': kinematic_path(scene, scene.data.qpos, reference),
                  'apple_position': scene.data.xpos[scene.objects['apple']].copy()}
        for key, image in images.items():
            arrays[key] = image
            _write_png(output/f'frame_{index:04d}_{key.rsplit(".",1)[-1]}.png', image)
        name = f'frame_{index:04d}.npz'
        np.savez_compressed(output/name, **arrays)
        receipt['snapshots'].append({'frame': index, 'file': name})
    try:
        receipt['verification'] = verify(trajectory, observer=observe)
    finally:
        if camera:
            camera.close()
    if receipt['verification']['status'] != 'CONTROL_RESIMULATION_PASS' or len(receipt['snapshots']) != 3:
        raise RuntimeError('Snapshot replay did not qualify')
    write_json(output/'snapshots.json', receipt)
    return receipt


def chunk_metrics(actions, reference, state, bounds):
    joints = actions[:, JOINTS]
    return {
        'finite': bool(np.isfinite(actions).all()),
        'joint_out_of_bounds_fraction': float(np.mean(np.any((joints < bounds[0]) | (joints > bounds[1]), axis=1))),
        'gripper_out_of_bounds_fraction': float(np.mean(np.any((actions[:, [7,15]] < 0) | (actions[:, [7,15]] > 1), axis=1))),
        'gripper_violation_peak_ratio': float(np.maximum(0., np.maximum(-actions[:, [7,15]], actions[:, [7,15]]-1.)).max()),
        'gripper_out_of_bounds_over_001_fraction': float(np.mean(np.any((actions[:, [7,15]] < -.01) | (actions[:, [7,15]] > 1.01), axis=1))),
        'first_joint_jump_rad': float(np.max(np.abs(joints[0]-state[JOINTS]))),
        'joint_step_peak_rad': float(np.max(np.abs(np.diff(np.vstack([state[JOINTS], joints]), axis=0)))),
        'left_joint_reference_rmse_rad': float(np.sqrt(np.mean((actions[:, :7]-reference[:, :7])**2))),
        'right_joint_deviation_peak_rad': float(np.max(np.abs(actions[:, 8:15]-state[8:15]))),
    }


def sample(snapshots, output, port, seeds, scales):
    from robot_arm.kitchen.model import build_scene
    from robot_arm.kitchen.limits import joint_control_limits
    receipt = json.loads((snapshots/'snapshots.json').read_text())
    scene = build_scene(layout_id=receipt['scene_layout'])
    lohi = [joint_control_limits(scene.model, scene.arms[side]) for side in ('left', 'right')]
    bounds = (np.concatenate([x[0] for x in lohi]), np.concatenate([x[1] for x in lohi]))
    output.mkdir(parents=True, exist_ok=False)
    client = PolicyClient(port=port)
    rows, actions_all, models_all, tcp_all = [], [], [], []
    for item in receipt['snapshots']:
        with np.load(snapshots/item['file']) as data:
            observation = {'frame': item['frame'], 'state': data['state'].tolist(),
                'cameras': receipt['camera_rig'],
                'images': {key: rgb_encode(data[key]) for key in data.files if key.startswith('observation.images.')}}
            for prompt_name, prompt in PROMPTS.items():
                for scale in scales:
                    for seed in seeds:
                        observation.update(prompt=prompt, sampling={'seed': seed, 'scale': scale})
                        action, model = client.infer(observation, reset=True)
                        if not rows:
                            repeated, _ = client.infer(observation, reset=True)
                            repeat_error = float(np.max(np.abs(action-repeated)))
                        tcp = kinematic_path(scene, data['qpos'], action)
                        metrics = chunk_metrics(action, data['reference_action'], data['state'], bounds)
                        metrics['left_tcp_reference_rmse_m'] = float(np.sqrt(np.mean(np.sum((tcp-data['reference_tcp'])**2, axis=1))))
                        metrics['left_tcp_endpoint_apple_distance_m'] = float(np.linalg.norm(tcp[-1]-data['apple_position']))
                        rows.append({'frame': item['frame'], 'prompt_key': prompt_name, 'prompt': prompt,
                                     'seed': seed, 'scale': scale, **metrics})
                        actions_all.append(action); models_all.append(model); tcp_all.append(tcp)
        print(json.dumps({'snapshot': item['frame'], 'chunks_completed': len(rows)}), flush=True)
    np.savez_compressed(output/'chunks.npz', actions=np.asarray(actions_all),
                        model_actions=np.asarray(models_all), left_tcp=np.asarray(tcp_all))
    write_json(output/'samples.json', {'schema': 'kitchen_noise_probe_v1', 'policy': client.metadata,
        'snapshots': str(snapshots.resolve()), 'noise': 'initial flow-matching Gaussian, not sensor/action execution noise',
        'rows': rows, 'same_seed_repeat_max_action_error': repeat_error, 'kinematics_only': True, 'no_dynamic_feasibility_claim': True})
    return rows


class ProbeClient(PolicyClient):
    def __init__(self, *, port, prompt, seed, scale):
        super().__init__(port=port)
        self.prompt, self.seed, self.scale = prompt, seed, scale
        self.chunks = []

    def infer(self, observation, **kwargs):
        seed = (self.seed + observation['frame'] * 1000003) % 2**63
        observation = {**observation, 'prompt': self.prompt,
                       'sampling': {'seed': seed, 'scale': self.scale}}
        actions, model = super().infer(observation, **kwargs)
        self.chunks.append((observation['frame'], seed, actions.copy(), model.copy()))
        return actions, model


def rollout(trajectory, output, rig, port, seeds, scales, seconds, initial_seed):
    from .rollout import run
    output.mkdir(parents=True, exist_ok=False)
    reports = []
    for prompt_name in ('apple', 'red_ball'):
        for scale in scales:
            for seed in seeds:
                directory = output/f'{prompt_name}_sigma{scale:g}_seed{seed}'
                client = ProbeClient(port=port, prompt=PROMPTS[prompt_name], seed=seed, scale=scale)
                report = run(trajectory, directory, client, seconds=seconds, clock='realtime',
                    video=True, audit=True, camera_rig=rig, initial_seed=initial_seed)
                report['probe'] = {'prompt_key': prompt_name, 'prompt': client.prompt,
                    'noise_seed': seed, 'noise_scale': scale, 'rtc': False,
                    'note': 'chunks.npz contains requested model chunks, including unexecuted tails'}
                write_json(directory/'report.json', report)
                if client.chunks:
                    np.savez_compressed(directory/'chunks.npz',
                        frames=np.asarray([x[0] for x in client.chunks]),
                        noise_seeds=np.asarray([x[1] for x in client.chunks]),
                        actions=np.asarray([x[2] for x in client.chunks]),
                        model_actions=np.asarray([x[3] for x in client.chunks]))
                reports.append({'output': str(directory), 'status': report['status'],
                    'success': report['task_success'], 'simulated_seconds': report['simulated_seconds'],
                    'guard_violations': report['guard_violations'], **report['probe']})
                write_json(output/'summary.json', reports)
                print(json.dumps(reports[-1]), flush=True)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['snapshot', 'sample', 'rollout'])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--trajectory', type=Path)
    parser.add_argument('--camera-rig', type=Path)
    parser.add_argument('--snapshots', type=Path)
    parser.add_argument('--port', type=int, default=8002)
    parser.add_argument('--seeds', type=int, nargs='+', default=[0, 1, 2])
    parser.add_argument('--scales', type=float, nargs='+', default=[.5, 1., 1.5])
    parser.add_argument('--seconds', type=float, default=15)
    parser.add_argument('--initial-seed', type=int, default=200000)
    args = parser.parse_args()
    from .sampling import sampling_parameters
    for seed in args.seeds:
        for scale in args.scales:
            sampling_parameters({'seed': seed, 'scale': scale})
    if args.seconds <= 0:
        parser.error('seconds must be positive')
    if args.command == 'snapshot':
        if not args.trajectory or not args.camera_rig:
            parser.error('snapshot requires trajectory and camera-rig')
        snapshot(args.trajectory, args.output, args.camera_rig)
    elif args.command == 'sample':
        if not args.snapshots:
            parser.error('sample requires snapshots')
        sample(args.snapshots, args.output, args.port, args.seeds, args.scales)
    else:
        if not args.trajectory or not args.camera_rig:
            parser.error('rollout requires trajectory and camera-rig')
        rollout(args.trajectory, args.output, args.camera_rig, args.port, args.seeds,
                args.scales, args.seconds, args.initial_seed)


if __name__ == '__main__':
    main()
