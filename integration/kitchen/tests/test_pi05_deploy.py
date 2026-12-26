"""Offline checks for the distributable V4 service and local simulation entry point."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from scripts.pi05_v4 import fetch, probe

ROOT = Path(__file__).resolve().parents[3]


class DeploymentTests(unittest.TestCase):
    def test_manifest_matches_published_checkpoints(self):
        for step, size in [('21999', 12440786384), ('15000', 12440804704)]:
            items = list(fetch.weights(step, 'https://example.org'))
            self.assertEqual(len(set(row[0] for row in items)), 19)
            self.assertEqual(sum(row[3] for row in items), size)
            self.assertTrue(all(p.is_relative_to(Path('weights') / step) for p, *_ in items))

    def test_tampered_file_is_never_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'asset'
            p.write_bytes(b'abc')
            self.assertTrue(fetch.valid(p, 'f2ba8f84ab5c1bce84a7b441cb1959cfc7093b7f', 3))
            p.write_bytes(b'abd')
            self.assertFalse(fetch.valid(p, 'f2ba8f84ab5c1bce84a7b441cb1959cfc7093b7f', 3))

    def test_bundle_runs_without_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / 'pi05.sh'
            package.write_bytes(subprocess.check_output(['bash', ROOT / 'scripts/pi05_v4/pack.sh']))
            proc = subprocess.run(['bash', package, 'status'], cwd=tmp, env=dict(os.environ, PI05_HOME=tmp),
                                  capture_output=True, text=True)
            self.assertEqual(proc.stdout.strip(), 'STOPPED', proc.stderr)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(len(list(Path(tmp).rglob('openpi_backend.py'))), 1)
            self.assertFalse(list(Path(tmp).rglob('.git')))

    def test_direct_case_and_original_h5(self):
        from integration.kitchen.vla import rollout
        for source, expected in [(['--case-id', 'kitchen_expert_v3:L1:apple', '--initial-seed', '100000'],
                                  'kitchen_expert_v3:L1:apple'), (['--trajectory', 'example.h5'], Path('example.h5'))]:
            with patch('sys.argv', ['rollout', *source, '--output', 'unused']), patch.object(
                    rollout, 'run', return_value={'status': 'POLICY_SUCCESS', 'task_success': True}) as run:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(rollout.main(), 0)
                self.assertEqual(run.call_args.args[0], expected)

    def test_probe_requires_trained_rtc(self):
        class Client:
            metadata = dict(backend='openpi', config='pi05_kitchen_bci_v4_b300', jax_platform='gpu',
                            rtc_enabled=True, rtc_mode='trained', execution_horizon=15,
                            action_horizon=50, checkpoint='/weights/21999')
            chunk_id = 0
            timings = [{}]

            def infer(self, observation, **kwargs):
                self.chunk_id += 1
                return np.zeros((50, 16)), None

        client = Client()
        with contextlib.redirect_stdout(io.StringIO()):
            probe.probe(client, '21999')
        self.assertEqual(client.chunk_id, 3)
        client.metadata.update(rtc_mode='guided')
        with self.assertRaises(RuntimeError):
            probe.probe(client, '21999')
