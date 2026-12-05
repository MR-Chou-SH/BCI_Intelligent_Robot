"""Research sampling validates requests without loading Torch or changing defaults."""
import unittest
from integration.kitchen.vla.sampling import sampling_parameters


class SamplingTests(unittest.TestCase):
    def test_valid_controls(self):
        self.assertEqual(sampling_parameters({'seed': 0, 'scale': 1}), (0, 1.))
        self.assertEqual(sampling_parameters({'seed': 2**63-1, 'scale': 0}), (2**63-1, 0.))

    def test_invalid_controls(self):
        for value in (None, {}, {'seed': True, 'scale': 1}, {'seed': -1, 'scale': 1},
                      {'seed': 2**63, 'scale': 1}, {'seed': 0, 'scale': float('nan')},
                      {'seed': 0, 'scale': float('inf')}, {'seed': 0, 'scale': -1},
                      {'seed': 0, 'scale': 2.01}, {'seed': 0, 'scale': True},
                      {'seed': 0, 'scale': 1, 'extra': 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sampling_parameters(value)


class ProbeContractTests(unittest.TestCase):
    def test_probe_preserves_observation_and_rtc_arguments(self):
        from unittest.mock import patch
        import numpy as np
        from integration.kitchen.vla.protocol import PolicyClient
        from integration.kitchen.vla.noise_probe import ProbeClient
        observation = {'frame': 10, 'prompt': 'original', 'state': [0.] * 16}
        prefix = np.zeros((3, 16))
        with patch.object(PolicyClient, 'infer', return_value=(prefix, prefix)) as remote:
            client = ProbeClient(port=8002, prompt='replacement', seed=3, scale=.5)
            client.infer(observation, reset=False, prefix=prefix, delay=2)
            sent = remote.call_args.args[0]
            self.assertEqual(sent['sampling'], {'seed': 10000033, 'scale': .5})
            self.assertEqual(sent['prompt'], 'replacement')
            self.assertEqual(observation['prompt'], 'original')
            self.assertEqual(remote.call_args.kwargs['delay'], 2)
            self.assertIs(remote.call_args.kwargs['prefix'], prefix)
            self.assertEqual(client.chunks[0][:2], (10, 10000033))

    def test_raw_gripper_violation_distinguishes_roundoff_from_material_error(self):
        import numpy as np
        from integration.kitchen.vla.noise_probe import chunk_metrics
        action = np.zeros((2, 16)); state = np.zeros(16)
        action[:, [7,15]] = 1.000001
        state[[7,15]] = .07  # State contains width in metres, not action ratios.
        bounds = (-np.ones(14), np.ones(14))
        values = chunk_metrics(action, action, state, bounds)
        self.assertEqual(values['gripper_out_of_bounds_fraction'], 1.)
        self.assertEqual(values['gripper_out_of_bounds_over_001_fraction'], 0.)
        self.assertEqual(values['first_joint_jump_rad'], 0.)
        action[0,7] = 1.1
        values = chunk_metrics(action, action, state, bounds)
        self.assertAlmostEqual(values['gripper_violation_peak_ratio'], .1)
        self.assertEqual(values['gripper_out_of_bounds_over_001_fraction'], .5)
