"""Exercise actual CUDA inference and RTC continuity without actuating anything."""
import argparse
import json
from pathlib import Path

import numpy as np

from integration.kitchen.vla.images import camera_rig
from integration.kitchen.vla.protocol import PolicyClient, rgb_encode


def probe(client, step):
    rig = camera_rig()
    rgb = rgb_encode(np.zeros((224, 224, 3), dtype=np.uint8))
    obs = dict(cameras=rig, images={v['key']: rgb for v in rig['views']},
               state=[0.] * 16, prompt='Place the apple directly on the serving tray.')
    for i, frame in enumerate((0, 9, 24)):
        previous = client.chunk_id
        actions, _ = client.infer(dict(obs, frame=frame), reset=i == 0, chunk_id=previous,
                                  prefix_start=(0, 9, 15)[i], delay=6 if i else 0)
        meta = client.metadata
        expected = dict(backend='openpi', config='pi05_kitchen_bci_v4_b300', jax_platform='gpu',
                        rtc_enabled=True, rtc_mode='trained', execution_horizon=15, action_horizon=50)
        if (any(meta.get(key) != value for key, value in expected.items())
                or Path(meta.get('checkpoint', '')).name != step
                or actions.shape != (50, 16) or client.chunk_id <= previous):
            raise RuntimeError('Unexpected model, RTC mode, chunk ID or action dimensions')
        print(json.dumps(dict(step=step, chunk=client.chunk_id, shape=actions.shape,
                              **client.timings[-1])), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('step', choices=('21999', '15000'), nargs='?', default='21999')
    parser.add_argument('--port', type=int, default=8001)
    args = parser.parse_args()
    probe(PolicyClient(port=args.port, timeout=300), args.step)
