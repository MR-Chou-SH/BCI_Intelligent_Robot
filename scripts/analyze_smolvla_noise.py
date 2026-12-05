"""Plot saved noise-probe arrays with system Python's matplotlib; no model loading."""
import argparse
import json
from pathlib import Path
import numpy as np
import os
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    root = parser.parse_args().root
    os.environ.setdefault('MPLCONFIGDIR', str(Path(tempfile.gettempdir())/'kitchen-noise-matplotlib'))
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from PIL import Image, ImageDraw
    snapshots = json.loads((root/'snapshots/snapshots.json').read_text())
    figure = plt.figure(figsize=(12, 13))
    summary = {}
    for column, name in enumerate(('zero_update', 'sft300')):
        report = json.loads((root/name/'samples.json').read_text())
        with np.load(root/name/'chunks.npz') as arrays:
            tcp, actions = arrays['left_tcp'], arrays['actions']
        rows = report['rows']
        summary[name] = {'same_seed_repeat_max_action_error': report['same_seed_repeat_max_action_error'],
                         'parameter_updates': report['policy'].get('task_parameter_updates')}
        for r, frame in enumerate(sorted({x['frame'] for x in rows})):
            axis = figure.add_subplot(3, 2, r*2+column+1, projection='3d')
            with np.load(root/'snapshots'/f'frame_{frame:04d}.npz') as data:
                ref, apple = data['reference_tcp'], data['apple_position']
                data_ref_action = data['reference_action']
            axis.plot(*ref.T, color='black', linewidth=2, label='expert next 2s')
            axis.scatter(*apple, color='red', s=35, label='apple')
            for p, color in (('apple', 'tab:blue'), ('red_ball', 'tab:orange')):
                for seed in (0, 1, 2):
                    i = next(i for i,x in enumerate(rows) if x['frame']==frame and x['prompt_key']==p and x['seed']==seed and x['scale']==1.)
                    axis.plot(*tcp[i].T, color=color, alpha=.65, linewidth=1, label=p if seed==0 else None)
            axis.set(title=f'{name}, frame {frame} ({frame/25:.2f}s)', xlabel='x (m)', ylabel='y (m)', zlabel='z (m)')
            if r == 0:
                axis.legend(fontsize=7)
            phase = {}
            for scale in (.5, 1., 1.5):
                selected = [i for i,x in enumerate(rows) if x['frame']==frame and x['scale']==scale and x['prompt_key']=='apple']
                xyz = tcp[selected]
                jaws = actions[selected][:,:,[7,15]]
                phase[str(scale)] = {key: float(np.mean([rows[i][key] for i in selected])) for key in
                    ('joint_out_of_bounds_fraction','gripper_out_of_bounds_fraction','first_joint_jump_rad',
                     'left_joint_reference_rmse_rad','left_tcp_reference_rmse_m','right_joint_deviation_peak_rad')}
                predicted_steps = np.diff(actions[selected,:,:7], axis=1)
                reference_steps = np.diff(data_ref_action[:,:7], axis=0)
                phase[str(scale)]['joint_step_rms_rad'] = float(np.sqrt(np.mean(predicted_steps**2)))
                phase[str(scale)]['reference_joint_step_rms_rad'] = float(np.sqrt(np.mean(reference_steps**2)))
                phase[str(scale)]['gripper_violation_peak_ratio'] = float(np.maximum(0., np.maximum(-jaws,jaws-1.)).max())
                phase[str(scale)]['gripper_out_of_bounds_over_001_fraction'] = float(np.mean(np.any((jaws < -.01) | (jaws > 1.01), axis=-1)))
                phase[str(scale)]['noise_pairwise_tcp_rms_m'] = float(np.mean([
                    np.sqrt(np.mean(np.sum((xyz[i]-xyz[j])**2,axis=-1)))
                    for i in range(len(xyz)) for j in range(i+1,len(xyz))]))
            for alternate in ('red_ball', 'hold'):
                distances = []
                for seed in (0,1,2):
                    left = next(i for i,x in enumerate(rows) if x['frame']==frame and x['prompt_key']=='apple' and x['seed']==seed and x['scale']==1.)
                    right = next(i for i,x in enumerate(rows) if x['frame']==frame and x['prompt_key']==alternate and x['seed']==seed and x['scale']==1.)
                    distances.append(np.sqrt(np.mean(np.sum((tcp[left]-tcp[right])**2,axis=-1))))
                phase['apple_vs_'+alternate+'_tcp_rms_m'] = float(np.mean(distances))
            summary[name][str(frame)] = phase
    figure.suptitle('Requested TCP paths from joint-target FK; no dynamic feasibility implied\nSame held-out observations, flow noise seeds 0/1/2, sigma=1; black = expert continuation')
    figure.tight_layout(rect=(0,0,1,.95)); figure.savefig(root/'tcp_paths.png', dpi=150)
    rollouts = {}
    for directory in ('zero_rollouts', 'zero_scaled_rollouts', 'sft300_rollouts', 'sft300_scaled_rollouts'):
        path = root/directory/'summary.json'
        if path.exists():
            rollouts[directory] = json.loads(path.read_text())
    summary['rollouts'] = rollouts
    (root/'analysis.json').write_text(json.dumps(summary,indent=2)+'\n')
    sheet = Image.new('RGB',(1024,1596),'white'); draw = ImageDraw.Draw(sheet)
    for r,item in enumerate(snapshots['snapshots']):
        for c,key in enumerate(('camera1','camera2')):
            image=Image.open(root/'snapshots'/f'frame_{item["frame"]:04d}_{key}.png')
            sheet.paste(image,(c*512,r*532+20))
            draw.text((c*512+8,r*532+3),f'Frame {item["frame"]} / {key}',fill='black')
    sheet.save(root/'camera_contact_sheet.png')
    print(json.dumps(summary,indent=2))


if __name__ == '__main__':
    main()
