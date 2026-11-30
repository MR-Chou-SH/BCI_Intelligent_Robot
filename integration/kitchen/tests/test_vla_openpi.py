"""π0.5 backend boundary checks; no JAX, torch or openpi import.

The ML parts (checkpoint load, model inference) are covered on a machine that
has openpi installed; these tests only pin the pure-Python contract: request
validation, key naming and checkpoint identity.
"""
import json
import tempfile
import unittest
from pathlib import Path
import numpy as np

from integration.kitchen.vla import openpi_backend
from integration.kitchen.vla.images import camera_rig
from integration.kitchen.vla.protocol import rgb_encode


def _request(rig, *, frame=0, state=None, prompt='Place the apple on the tray.'):
    rgb = np.zeros((224, 224, 3), np.uint8)
    return {'frame': frame, 'schema': 'kitchen_vla_v1',
            'state': np.zeros(16, np.float32).tolist() if state is None else state,
            'prompt': prompt, 'cameras': rig,
            'images': {v['key']: rgb_encode(rgb) for v in rig['views'] if v['enabled']}}


class OpenpiBoundaryTests(unittest.TestCase):
    def test_frame_uses_openpi_key_names_and_request_prompt(self):
        rig = camera_rig()
        frame = openpi_backend.observation_frame(_request(rig, prompt='  Turn on the microwave.  '), rig)
        self.assertEqual(set(frame), {'observation/state', 'prompt',
                                     'observation/images/camera1', 'observation/images/camera2',
                                     'observation/images/camera3'})
        self.assertEqual(frame['prompt'], '  Turn on the microwave.  ')
        self.assertEqual(frame['observation/state'].shape, (16,))
        self.assertEqual(frame['observation/images/camera3'].shape, (224, 224, 3))

    def test_state_must_be_sixteen_finite_values(self):
        rig = camera_rig()
        for bad in (np.zeros(15, np.float32), np.full(16, np.nan, np.float32)):
            with self.assertRaises(ValueError):
                openpi_backend.observation_frame(_request(rig, state=np.asarray(bad).tolist()), rig)

    def test_prompt_is_required(self):
        rig = camera_rig()
        for bad in ('', '   ', None):
            with self.assertRaises(ValueError):
                openpi_backend.observation_frame(_request(rig, prompt=bad), rig)

    def test_camera_rig_must_match_the_training_rig(self):
        rig = camera_rig()
        rig['views'][2]['enabled'] = False
        with self.assertRaises(ValueError):
            openpi_backend.observation_frame(_request(rig), camera_rig())

    def test_checkpoint_digest_separates_checkpoints_and_rejects_partials(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for step, size in (('5000', 4), ('9000', 7)):
                checkpoint = root / step
                (checkpoint / 'params').mkdir(parents=True)
                (checkpoint / 'params' / 'manifest.ocdbt').write_bytes(b'x' * size)
                (checkpoint / 'params' / 'd').mkdir()
                (checkpoint / 'params' / 'd' / 'shard').write_bytes(b'y')
                (checkpoint / '_CHECKPOINT_METADATA').write_text(json.dumps({'step': int(step)}))
                stats = checkpoint / 'assets' / 'kitchen_bci_v3_40pi_20261114'
                stats.mkdir(parents=True)
                (stats / 'norm_stats.json').write_text('{"norm_stats": {}}')
            first, count = openpi_backend.checkpoint_digest(root / '5000')
            second, _ = openpi_backend.checkpoint_digest(root / '9000')
            self.assertEqual(count, 1)
            self.assertNotEqual(first, second)
            self.assertEqual(len(first), 64)
            (root / '5000' / 'assets' / 'kitchen_bci_v3_40pi_20261114' / 'norm_stats.json').unlink()
            with self.assertRaises(ValueError):
                openpi_backend.checkpoint_digest(root / '5000')
            with self.assertRaises(ValueError):
                openpi_backend.checkpoint_digest(root)


class OpenpiBackendLoopTests(unittest.TestCase):
    """server -> backend -> protocol round trip with a stub policy (no JAX)."""

    def _checkpoint(self, root):
        checkpoint = Path(root)
        (checkpoint / 'params').mkdir(parents=True)
        (checkpoint / 'params' / 'manifest.ocdbt').write_bytes(b'x')
        stats = checkpoint / 'assets' / 'kitchen_bci_v3_40pi_20261114'
        stats.mkdir(parents=True)
        (stats / 'norm_stats.json').write_text('{"norm_stats": {}}')
        return checkpoint

    def test_served_chunk_is_sixteen_wide_and_metadata_is_stable(self):
        import sys
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from integration.kitchen.vla.protocol import PolicyClient
        from integration.kitchen.vla.server import serve

        class Stub:
            """Records what the policy received and returns a fixed 50x16 chunk."""

            def __init__(self):
                self.calls, self.noises, self.resets, self.action_horizon = [], [], 0, 50

            def infer(self, frame, noise=None):
                self.calls.append(frame)
                self.noises.append(noise)
                # KitchenBCIOutputs slices the model's 32-dim output to 16 dims.
                return {'actions': np.zeros((50, 16), np.float32)}

            def reset(self):
                self.resets += 1

        stub, stub_config = Stub(), SimpleNamespace(model=SimpleNamespace(action_horizon=50, action_dim=32))
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = self._checkpoint(temp)
            with patch.dict(sys.modules, {'jax': SimpleNamespace(devices=lambda: [SimpleNamespace(platform='gpu')])}), \
                    patch.object(openpi_backend, 'load', return_value=(stub_config, stub)):
                backend = openpi_backend.OpenpiBackend('pi05_kitchen_bci', checkpoint)
                self.assertEqual(backend.metadata['model_sha256'], backend.metadata['checkpoint_digest'])
                server = serve(backend, '127.0.0.1', 0)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    client = PolicyClient('127.0.0.1', server.server_port, timeout=30)
                    rig = camera_rig()
                    observation = _request(rig, frame=3)
                    actions, model = client.infer(observation, reset=True)
                    client.infer({**observation, 'frame': 13})
                    client.infer(observation, reset=True)
                finally:
                    server.shutdown()
                    server.server_close()
        self.assertEqual(actions.shape, (50, 16))
        self.assertEqual(model.shape, (50, 16))
        self.assertEqual(stub.resets, 2)
        # Noise restarts with the episode: episode 2 sees exactly episode 1's first draw.
        self.assertEqual(stub.noises[0].shape, (50, 32))
        np.testing.assert_array_equal(stub.noises[0], stub.noises[2])
        self.assertFalse(np.array_equal(stub.noises[0], stub.noises[1]))
        # The backend saw the openpi key names, not the wire key names.
        self.assertEqual(set(stub.calls[0]), {'observation/state', 'prompt', 'observation/images/camera1',
                                              'observation/images/camera2', 'observation/images/camera3'})
        self.assertEqual(client.metadata['backend'], 'openpi')

    def test_backend_rejects_cuda_request_on_a_cpu_only_jax(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = self._checkpoint(temp)
            config = SimpleNamespace(model=SimpleNamespace(action_horizon=50, action_dim=32))
            with patch.dict(sys.modules, {'jax': SimpleNamespace(devices=lambda: [SimpleNamespace(platform='cpu')])}), \
                    patch.object(openpi_backend, 'load', return_value=(config, None)):
                with self.assertRaises(ValueError):
                    openpi_backend.OpenpiBackend('pi05_kitchen_bci', checkpoint)
                # CPU inference is allowed when explicitly requested.
                backend = openpi_backend.OpenpiBackend('pi05_kitchen_bci', checkpoint, device='cpu')
                self.assertEqual(backend.metadata['jax_platform'], 'cpu')


if __name__ == '__main__':
    unittest.main()
