"""Explicit flow-noise controls for reproducible research probes (not sensor noise)."""
import math


def sampling_parameters(value):
    if not isinstance(value, dict) or set(value) != {'seed', 'scale'}:
        raise ValueError('Sampling needs exactly seed and scale')
    seed, scale = value['seed'], value['scale']
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError('Sampling seed must be an integer in [0, 2**63)')
    if type(scale) not in (int, float) or not math.isfinite(scale) or not 0 <= scale <= 2:
        raise ValueError('Sampling scale must be finite and in [0,2]')
    return seed, float(scale)
