"""Run a kitchen rollout on Suanjia and serve read-only Unity world frames on loopback."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import socket
import struct
import subprocess
import tarfile
import time
import uuid
import zlib

if __package__:
    from .connect import deploy, select_instance, until
else:
    from connect import deploy, select_instance, until

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent if (HERE / 'pack.sh').is_file() else HERE
HOME = '/root/sj-tmp/kitchen-pi05-v4'


def bundle():
    if ROOT == HERE:
        return (HERE / 'sim.tar.xz').read_bytes()
    files = subprocess.check_output(['git', 'ls-files', 'integration/kitchen',
                                     'robot_arm/kitchen', 'robot_arm/assets'], cwd=ROOT).decode().splitlines()
    paths = {'scripts/pi05_v4/sim.sh', 'robot_arm/requirements-kitchen-research.txt',
             'integration/kitchen/vla/cloud_rollout.py'}
    for name in files:
        path = Path(name)
        if set(path.parts) & {'tests', 'rl', 'tools', '__pycache__'}:
            continue
        if path.suffix in {'.py', '.json', '.xml', '.stl', '.obj', '.png'}:
            paths.add(name)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:xz', preset=6) as tar:
        for name in sorted(paths):
            if (ROOT / name).is_symlink() or not (ROOT / name).is_file():
                raise ValueError(name)
            tar.add(ROOT / name, arcname=name, recursive=False)
    return data.getvalue()


def upload(ssh):
    packed = bundle()
    digest = hashlib.sha256(packed).hexdigest()
    print(f'Uploading {len(packed)} bytes of simulator code and assets', flush=True)
    # The terminal is raw before transfer. Read an exact ASCII length and verify
    # before unpacking. Do not pass the archive to the interactive shell.
    step = 192 * 1024
    code = f"""
import base64, hashlib, sys, subprocess
from pathlib import Path
parts = []
for i in range(0, {len(packed)}, {step}):
    if not i: print('SIM_READY',flush=True)
    digest = sys.stdin.buffer.read(64).decode()
    if not all(c in '0123456789abcdef' for c in digest): raise ValueError(digest)
    path = Path('sim-cache') / digest
    path.parent.mkdir(exist_ok=True)
    block = path.read_bytes() if path.is_file() else b''
    if hashlib.sha256(block).hexdigest() != digest:
        print('SIM_SEND', flush=True)
        n = min({len(packed)} - i, {step})
        block = base64.b64decode(sys.stdin.buffer.read((n+2)//3*4), validate=True)
        if hashlib.sha256(block).hexdigest() != digest: raise ValueError('Bad part')
        path.write_bytes(block)
    else:
        print('SIM_HAVE',flush=True)
    parts.append(block)
sys.stdin.buffer.read(1)
raw = b''.join(parts)
if hashlib.sha256(raw).hexdigest() != '{digest}':
    raise ValueError('Simulator checksum mismatch')
subprocess.run(['tar', 'xJf', '-', '-C', 'sim'], input=raw, check=True)
print('SIM_INSTALLED', flush=True)
"""
    payload = base64.b64encode(code.encode()).decode()
    ssh.stdin.write(f"""umask 077 && cd {HOME} && mkdir -p sim && stty raw -echo && python3 -u -c 'import base64;exec(base64.b64decode("{payload}"))'\r""".encode())
    until(ssh.stdout, b'SIM_READY\n')
    for i in range(0, len(packed), step):
        block = packed[i:i+step]
        ssh.stdin.write(hashlib.sha256(block).hexdigest().encode())
        status = until(ssh.stdout, b'\n', seconds=120)
        if b'SIM_SEND' in status:
            view = memoryview(base64.b64encode(block))
            while view:
                view = view[ssh.stdin.write(view[:65536]):]
        elif b'SIM_HAVE' not in status:
            raise RuntimeError(status)
        print(f'{i+len(block)}/{len(packed)}', flush=True)
    ssh.stdin.write(b'!')
    until(ssh.stdout, b'SIM_INSTALLED', seconds=300)


class Relay:
    """A slow viewer may reconnect. Never queue a movie on the local socket."""
    def __init__(self, port):
        self.server = socket.create_server(('127.0.0.1', port))
        self.server.setblocking(False)
        self.clients = []

    def publish(self, line):
        try:
            client, _ = self.server.accept()
            client.setblocking(False)
            self.clients.append(client)
        except BlockingIOError:
            pass
        for client in self.clients.copy():
            try:
                client.sendall(line)
            except OSError:
                self.clients.remove(client)
                client.close()

    def close(self):
        self.server.close()
        for client in self.clients:
            client.close()


def replay(path, relay):
    start = time.monotonic()
    first = None
    session = uuid.uuid4().hex
    with path.open('rb') as stream:
        for line in stream:
            world = json.loads(line)
            if first is None:
                first = world['simTick']
            time.sleep(max(0, start + (world['simTick'] - first) / 500 - time.monotonic()))
            world['runtimeSession'] = session
            relay.publish(json.dumps(world).encode() + b'\n')
    if first is None:
        raise ValueError('No world snapshots in replay')


def decode_pose(packet, last, codec):
    if last is None:
        raise ValueError('Missing scene keyframe')
    count = len(last['bodies'])
    data = codec.decompress(packet, 81 + 28 * count)
    seq, tick, *values = struct.unpack(f'<QQ{16+7*count}f', data)
    bodies = []
    for i, body in enumerate(last['bodies']):
        offset = 16 + 7*i
        bodies.append(dict(body, position=values[offset:offset+3], quaternion_wxyz=values[offset+3:offset+7]))
    return dict(last, sequence=seq, simTick=tick, state16=values[:16], bodies=bodies)


def receive(stream, output, relay):
    output.mkdir(parents=True, exist_ok=False)
    arrivals = []
    last = None
    wire = 0
    codec = zlib.decompressobj()
    with (output / 'world.jsonl').open('xb') as recording:
        while True:
            line = stream.readline(2**20)
            if not line or not line.endswith(b'\n') or line.strip() == b'SIM_FAILED':
                raise ConnectionError('Cloud rollout ended without report')
            if not line.startswith((b'WORLD ', b'POSE ', b'REPORT ')):
                print(line.decode(errors='replace').strip(), flush=True)
                continue
            packet = base64.b64decode(line.split()[1], validate=True)
            if line.startswith(b'POSE '):
                value = decode_pose(packet, last, codec)
                raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
            else:
                raw = zlib.decompress(packet)
                value = json.loads(raw)
            if line.startswith(b'REPORT '):
                break
            if value['type'] != 'world' or value['schema'] != 1:
                raise ValueError('Invalid world schema')
            if last is None:
                print('Receiving scene', value['sceneHash'], flush=True)
            elif (last['sceneHash'] != value['sceneHash'] or value['sequence'] <= last['sequence']
                  or value['simTick'] < last['simTick']):
                raise ValueError('Unexpected scene change or out-of-order world')
            last = value
            wire += len(line)
            arrivals.append(time.monotonic())
            recording.write(raw + b'\n')
            relay.publish(raw + b'\n')
    gaps = sorted(round(1000*(b-a), 2) for a, b in zip(arrivals[1:], arrivals[2:]))
    value['local_stream'] = dict(frames=len(arrivals), bytes=wire,
                                 steady_gap_p95_ms=gaps[int(.95*len(gaps))] if gaps else None,
                                 steady_gap_max_ms=max(gaps, default=None))
    if len(arrivals) > 2:
        value['local_stream']['steady_hz'] = (len(arrivals)-2)/(arrivals[-1]-arrivals[1])
    (output / 'report.json').write_text(json.dumps(value, indent=2) + '\n')
    print(output, value['status'], value['local_stream'], flush=True)
    if not arrivals or value['status'] == 'POLICY_ERROR':
        raise RuntimeError(value.get('error', 'Missing world frames'))
    return value


def live(args, relay):
    command = ['ssh', '-tt', '-e', 'none', '-o', 'ForwardAgent=no', '-o', 'ServerAliveInterval=30',
               '-p', str(args.p), '--', args.host]
    if args.S:
        command[1:1] = ['-S', args.S, '-o', 'BatchMode=yes']
    ssh = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    try:
        select_instance(ssh, args.instance)
        if args.deploy:
            deploy(ssh)
        setup = args.deploy or args.update_sim
        if setup:
            upload(ssh)
        run = f"bash sim/scripts/pi05_v4/sim.sh {'setup ' if setup else ''}{args.case} {args.seed} {args.seconds} {args.clock}"
        # A terminal can prepend bracketed-paste escape codes to the first
        # stdout line. Consume the interactive prompt before the keyframe.
        ssh.stdin.write(b"stty raw -echo && echo SIM'_'STREAM\r")
        until(ssh.stdout, b'SIM_STREAM\n')
        ssh.stdin.write(f"cd {HOME} && echo && flock -n sim.lock {run} || echo SIM_FAILED\r".encode())
        output = args.output or ROOT / 'tmp' / ('cloud-' + time.strftime('%Y%m%d-%H%M%S'))
        return receive(io.BufferedReader(ssh.stdout), output, relay)
    finally:
        ssh.terminate()
        ssh.wait(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', nargs='?')
    parser.add_argument('instance', nargs='?')
    parser.add_argument('-p', type=int, default=2020)
    parser.add_argument('-S', help='OpenSSH control socket')
    parser.add_argument('--port', type=int, default=11032)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--deploy', action='store_true', help='Deploy model and simulator before running')
    mode.add_argument('--update-sim', action='store_true', help='Only update simulator before running')
    mode.add_argument('--replay', type=Path, help='Loop a local world.jsonl without SSH')
    parser.add_argument('--case', default='L1:apple')
    parser.add_argument('--seed', type=int, default=100000)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--clock', choices=['realtime', 'sync'], default='realtime')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not args.replay and not (args.host and args.instance):
        parser.error('host and instance are required for live mode')
    if not re.fullmatch(r'[A-Za-z0-9_]+(:[A-Za-z0-9_]+)+', args.case) or not 1 <= args.seconds <= 300:
        parser.error('Expected a case like L1:apple and 1..300 seconds')
    relay = Relay(args.port)
    try:
        print(f'Unity TCP 127.0.0.1:{args.port}', flush=True)
        if args.replay:
            while True:
                replay(args.replay, relay)
                time.sleep(1)
        elif not live(args, relay).get('clean_success'):
            raise SystemExit('Rollout did not pass clean_success. See report.json')
    except KeyboardInterrupt:
        pass
    finally:
        relay.close()


if __name__ == '__main__':
    main()
