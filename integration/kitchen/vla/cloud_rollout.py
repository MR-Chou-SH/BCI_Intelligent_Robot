"""Cloud-only MuJoCo owner. Send complete, droppable snapshots to the SSH terminal."""
import argparse
import base64
import json
from pathlib import Path
import queue
import struct
import threading
import uuid
import zlib

from .protocol import PolicyClient
from .rollout import run


def encode(value):
    raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
    return base64.b64encode(zlib.compress(raw, 1)).decode()


def pose_packet(world, codec):
    values = list(world['state16'])
    for body in world['bodies']:
        values.extend(body['position'])
        values.extend(body['quaternion_wxyz'])
    data = struct.pack(f'<QQ{len(values)}f', world['sequence'], world['simTick'], *values)
    return base64.b64encode(codec.compress(data) + codec.flush(zlib.Z_SYNC_FLUSH)).decode()


class Snapshots:
    def __init__(self):
        self.pending = queue.Queue(maxsize=1)
        self.worker = threading.Thread(target=self.write, daemon=True)
        self.worker.start()

    def submit(self, world):
        # world() returns a detached copy. Keep RGB and episode metadata in the VM.
        world.pop('episode', None)
        if not self.worker.is_alive():
            raise ConnectionError('State transport closed')
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        self.pending.put_nowait(world)

    def write(self):
        # SSH guarantees ordered delivery. Compress only *after* dropping stale
        # snapshots. Shared deflate history removes stationary bodies on the wire.
        codec = zlib.compressobj(1)
        first = True
        while (world := self.pending.get()) is not None:
            if first or world['stopped']:
                print('WORLD ' + encode(world), flush=True)
                first = False
            else:
                print('POSE ' + pose_packet(world, codec), flush=True)

    def finish(self):
        self.pending.put(None, timeout=10)
        self.worker.join(10)
        if self.worker.is_alive():
            raise TimeoutError('State transport stalled')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('case')
    parser.add_argument('seed', type=int)
    parser.add_argument('seconds', type=int)
    parser.add_argument('clock', choices=['realtime', 'sync'])
    args = parser.parse_args()
    output = Path('../runs') / uuid.uuid4().hex
    states = Snapshots()
    try:
        report = run('kitchen_expert_v3:' + args.case, output, PolicyClient(),
                     seconds=args.seconds, clock=args.clock, initial_seed=args.seed,
                     execution_chunk=15, rtc=True, audit=True, on_world=states.submit)
    finally:
        states.finish()
    print('REPORT ' + encode(report), flush=True)


if __name__ == '__main__':
    main()
