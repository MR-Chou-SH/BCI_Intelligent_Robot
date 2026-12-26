"""π0.5 (openpi) policy backend. Import ONLY inside the isolated learning environment.

The simulator talks to this through the same versioned JSON protocol as the
SmolVLA backend (``protocol.py``); nothing here is imported in the MuJoCo process.

Checkpoints are openpi JAX checkpoints: ``params/`` plus
``assets/<dataset>/norm_stats.json`` copied in by training. As in openpi's own
serving, the training config's dataset repack step (including the training-only
``InstructionGranularity`` prompt mixing) is NOT applied at inference: requests are
built directly with the repacked key names and the request's ``prompt`` is used
verbatim.

Flow-matching noise is drawn from ``numpy.random.default_rng(seed)`` restarted at every
episode reset, so a lockstep rollout depends only on (scene, checkpoint, seed) and
not on how many requests the server answered before.

Real-time chunking (``rtc=True``): openpi's ``Policy`` keeps the raw model-space
chunk it last returned and constrains the next one to agree with the part the
client is still executing. The request carries ``rtc/chunk_id`` and
``rtc/prefix_start``; execution mode GUIDED is training-free, so it works with the
checkpoints trained without RTC conditioning (TRAINED needs rtc_training_max_delay).
"""
from pathlib import Path

# Absolute kernel frame index -> measured robot state and images (see protocol.py).
STATE_DIM = ACTION_DIM = 16
FPS = 25


def observation_frame(request, rig):
    """Validate one protocol request and build an openpi policy input dict.

    Contains no ML imports so the boundary can be tested without JAX installed.
    """
    import numpy as np

    from .protocol import observation_images

    images = observation_images(request, rig)
    state = np.asarray(request['state'], dtype=np.float32)
    if state.shape != (STATE_DIM,) or not np.isfinite(state).all():
        raise ValueError('Invalid proprioception')
    prompt = request.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('Missing instruction prompt')
    frame = {'observation/state': state, 'prompt': prompt}
    for key, rgb in images.items():
        # observation.images.camera1 -> observation/images/camera1
        frame['observation/images/' + key.rsplit('.', 1)[-1]] = rgb
    return frame


def checkpoint_digest(checkpoint):
    """Cheap deterministic identity of a JAX checkpoint (paths, sizes, metadata).

    Hashing all 12 GB of parameters at every server start is wasteful; the
    parameter tree layout plus ``_CHECKPOINT_METADATA`` (step, config name) is
    enough to tell two checkpoints apart and to detect a truncated copy.
    """
    import hashlib

    checkpoint = Path(checkpoint)
    params = checkpoint / 'params'
    if not params.is_dir():
        raise ValueError(f'Not an openpi JAX checkpoint (no params/): {checkpoint}')
    entries = [f'{item.relative_to(checkpoint).as_posix()}:{item.stat().st_size}'
               for item in sorted(params.rglob('*')) if item.is_file()]
    if not entries:
        raise ValueError(f'Empty parameter tree: {params}')
    hasher = hashlib.sha256('\n'.join(entries).encode())
    metadata = checkpoint / '_CHECKPOINT_METADATA'
    if metadata.is_file():
        hasher.update(b'\0' + metadata.read_bytes())
    stats = sorted((checkpoint / 'assets').rglob('norm_stats.json'))
    if not stats:
        raise ValueError(f'Checkpoint has no norm stats under assets/: {checkpoint}')
    for path in stats:
        hasher.update(b'\0' + path.read_bytes())
    return hasher.hexdigest(), len(stats)


def load(config_name, checkpoint, *, num_steps=None, rtc_config=None):
    """Build an openpi ``Policy``; norm stats come from the checkpoint's assets/."""
    from openpi.policies import policy_config
    from openpi.training import config as _config

    config = _config.get_config(config_name)
    sample_kwargs = None if num_steps is None else {'num_steps': int(num_steps)}
    # No repack_transforms: the dataset repack (and its training-only prompt
    # mixing) reads dataset columns such as ``action`` that a request never has.
    return config, policy_config.create_trained_policy(config, checkpoint, sample_kwargs=sample_kwargs,
                                                       rtc_config=rtc_config)


class OpenpiBackend:
    """openpi π0.5 checkpoint behind the kitchen protocol's backend interface."""

    def __init__(self, config_name, checkpoint, *, device='cuda', num_steps=None, seed=0, rtc=False,
                 rtc_mode='guided', rtc_max_guidance_weight=10.0, execution_horizon=10):
        import jax

        from .images import camera_rig

        self.config_name, self.checkpoint = config_name, str(Path(checkpoint).resolve())
        self.rig = camera_rig()
        if execution_horizon is not None and not 1 <= execution_horizon <= 50:
            raise ValueError('execution_horizon must be1..50')
        if rtc_mode not in ('guided', 'trained'):
            raise ValueError("rtc_mode must be 'guided' or 'trained'")
        self.rtc = bool(rtc)
        self.rtc_mode = rtc_mode if self.rtc else None
        if self.rtc:
            from openpi.models import rtc as _rtc
            if rtc_mode == 'trained':
                self.rtc_config = _rtc.RTCConfig(mode=_rtc.RTCMode.TRAINED)
            else:
                self.rtc_config = _rtc.RTCConfig(mode=_rtc.RTCMode.GUIDED,
                                                 max_guidance_weight=float(rtc_max_guidance_weight))
        else:
            self.rtc_config = None
        self.execution_horizon = execution_horizon
        self.config, self.policy = load(config_name, checkpoint, num_steps=num_steps, rtc_config=self.rtc_config)
        self.last_chunk_id = 0
        self.action_horizon = int(self.config.model.action_horizon)
        self.model_action_dim = int(self.config.model.action_dim)
        self.seed, self.noise = int(seed), None
        device_kind = jax.devices()[0].platform
        if device == 'cuda' and device_kind != 'gpu':
            raise ValueError(f'Requested cuda inference but JAX sees only {device_kind} devices')
        digest, stats_files = checkpoint_digest(checkpoint)
        # model_sha256 keeps the same identity key the SmolVLA checkpoints use, so
        # evaluate.py's per-episode identity check works unchanged.
        self.metadata = {
            'backend': 'openpi', 'config': config_name, 'checkpoint': self.checkpoint,
            'checkpoint_digest': digest, 'model_sha256': digest, 'norm_stats_files': stats_files,
            'fps': FPS, 'action_horizon': self.action_horizon,
            'num_steps': None if num_steps is None else int(num_steps),
            'rtc_enabled': self.rtc, 'rtc_mode': self.rtc_mode,
            'rtc_max_guidance_weight': float(rtc_max_guidance_weight) if (self.rtc and rtc_mode == 'guided') else None,
            'execution_horizon': execution_horizon, 'prompt_mode': 'request', 'jax_platform': device_kind,
            'noise': 'numpy default_rng(inference_seed), restarted at each episode reset',
            'camera_rig': self.rig,
        }

    def infer(self, request):
        import numpy as np

        frame = observation_frame(request, self.rig)
        if request.get('reset') or self.noise is None:
            self.policy.reset()
            self.noise = np.random.default_rng(self.seed)
        noise = self.noise.standard_normal((self.action_horizon, self.model_action_dim)).astype(np.float32)
        if self.rtc:
            rtc = request.get('rtc') or {}
            frame = {
                # The server keeps the previous chunk, so only its identity and how much of
                # it is already executed travel over the wire.
                'rtc/prev_chunk_id': int(rtc.get('chunk_id', 0)),
                'rtc/prefix_start': int(rtc.get('prefix_start', 0)),
                'rtc/inference_delay': int(request.get('inference_delay', 0)),
                'rtc/execution_horizon': self.execution_horizon,
                **frame,
            }
        output = self.policy.infer(frame, noise=noise)
        self.last_chunk_id = int(output.get('rtc/chunk_id', 0)) if self.rtc else 0
        actions = np.asarray(output['actions'], dtype=np.float32)
        if actions.shape != (self.action_horizon, ACTION_DIM) or not np.isfinite(actions).all():
            raise ValueError(f'Unexpected openpi action chunk {actions.shape}')
        return actions, actions.copy()
