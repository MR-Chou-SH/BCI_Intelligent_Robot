"""Linux client for Suanjia's interactive instance menu. Only relay kitchen /infer."""
import argparse
import base64
import hashlib
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import re
import select
import subprocess
import time
import zlib

# ASCII framing tolerates the gateway's terminal encoding. Images stay lossless.
WORKER = '''
import sys, base64, zlib, http.client
print("PI05_CONNECTED",flush=True)
for line in sys.stdin.buffer:
    if not line.strip(): break
    body = zlib.decompress(base64.b64decode(line))
    conn = http.client.HTTPConnection("127.0.0.1", 8001, timeout=300)
    conn.request("POST","/infer",body,{"Content-Type":"application/json"})
    reply = conn.getresponse()
    print(reply.status,base64.b64encode(zlib.compress(reply.read())).decode(),flush=True)
    conn.close()
'''


def until(pipe, marker, seconds=60, limit=131072):
    data = bytearray()
    end = time.monotonic() + seconds
    while marker not in data:
        if not select.select([pipe], [], [], max(0, end - time.monotonic()))[0]:
            raise TimeoutError(f'SSH did not reach {marker!r}')
        block = os.read(pipe.fileno(), 65536)
        if not block or len(data) + len(block) > limit:
            raise ConnectionError('SSH channel closed or response too large')
        data.extend(block)
    return bytes(data)


def deploy(ssh):
    """Send the allowlisted bundle to the chosen instance without a second login."""
    here = Path(__file__).resolve().parent
    if (here / 'pack.sh').is_file():
        bundle = subprocess.check_output(['bash', here / 'pack.sh'])
    else:
        bundle = (here / 'pi05-v4.sh').read_bytes()
    # Stay below the terminal's canonical line limit. Ensure the shell is in the
    # data directory before sending the bundle, and never echo its body.
    ssh.stdin.write(b"stty -echo && umask 077 && mkdir -p /root/sj-tmp/kitchen-pi05-v4 && "
                    b"cd /root/sj-tmp/kitchen-pi05-v4 && echo PI05'_'UPLOAD\r")
    until(ssh.stdout, b'PI05_UPLOAD')
    data = base64.b64encode(bundle)
    for i in range(0, len(data), 1800):
        redirect = b'>>' if i else b'>'
        ssh.stdin.write(b'echo ' + data[i:i+1800] + b' | base64 -d ' + redirect + b'pi05-v4.sh.new\r')
    digest = hashlib.sha256(bundle).hexdigest().encode()
    ssh.stdin.write(b"echo '" + digest + b"  pi05-v4.sh.new' | sha256sum -c - && "
                    b"mv pi05-v4.sh.new pi05-v4.sh && bash pi05-v4.sh deploy 21999 >deploy.log 2>&1 "
                    b"&& echo OK_PI05_DONE || echo ERROR_PI05_DONE\r")
    print('Deploying. See /root/sj-tmp/kitchen-pi05-v4/deploy.log in the container.', flush=True)
    result = until(ssh.stdout, b'_PI05_DONE', seconds=10800, limit=2**20)
    if b'OK_PI05_DONE' not in result:
        raise RuntimeError('Check the uploaded bundle and deploy.log in the container')


def select_instance(ssh, instance):
    menu = until(ssh.stdout, '输入服务器序号>'.encode(), seconds=120).decode(errors='replace')
    choices = re.findall(r'(?m)^\s*(\d+)\s+' + re.escape(instance) + r'-', menu)
    if len(choices) != 1:
        raise ValueError('Instance ID missing or ambiguous, check the cloud console')
    # The menu reads one key at a time. Wait for the index echo before Enter.
    ssh.stdin.write(choices[0].encode())
    until(ssh.stdout, choices[0].encode())
    ssh.stdin.write(b'\r')
    until(ssh.stdout, b'# ')


def connect(ssh, instance, install=False):
    select_instance(ssh, instance)
    if install:
        deploy(ssh)
    # The remote command and destination are fixed. OpenSSH handles authentication.
    code = base64.b64encode(WORKER.encode()).decode()
    ssh.stdin.write(f"""stty raw -echo && exec python3 -u -c 'import base64;exec(base64.b64decode("{code}"))'\r""".encode())
    until(ssh.stdout, b'PI05_CONNECTED\n')


class InferenceHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != '/infer' or self.headers.get('Host') not in self.server.allowed:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 8 * 1024 * 1024:
                raise ValueError
            data = self.rfile.read(length)
            if json.loads(data).get('schema') != 'kitchen_vla_v1':
                raise ValueError
        except (ValueError, AttributeError):
            self.send_error(400)
            return
        ssh = self.server.ssh
        try:
            ssh.stdin.write(base64.b64encode(zlib.compress(data, 1)) + b'\n')
            status, payload = until(ssh.stdout, b'\n', 310).strip().split(b' ', 1)
            body = zlib.decompress(base64.b64decode(payload, validate=True))
            self.send_response(int(status))
        except (OSError, ValueError, zlib.error) as error:
            self.send_error(502)
            raise SystemExit(f'SSH inference connection lost: {error}') from error
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', help='user@host or SSH config alias')
    parser.add_argument('instance', help='exact instance ID from the menu')
    parser.add_argument('-p', type=int, default=2020)
    parser.add_argument('-S', help='Reuse this existing OpenSSH control socket')
    parser.add_argument('--deploy', action='store_true', help='Upload and start 21999 before connecting')
    parser.add_argument('--port', type=int, default=8001)
    args = parser.parse_args()
    command = ['ssh', '-tt', '-e', 'none', '-o', 'ForwardAgent=no', '-o', 'ServerAliveInterval=30',
               '-p', str(args.p), '--', args.host]
    if args.S:
        command[1:1] = ['-S', args.S, '-o', 'BatchMode=yes']
    with HTTPServer(('127.0.0.1', args.port), InferenceHandler) as server:
        ssh = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        try:
            connect(ssh, args.instance, args.deploy)
            server.ssh = ssh
            server.allowed = {f'127.0.0.1:{args.port}', f'localhost:{args.port}'}
            print(f'Connected. Local endpoint http://127.0.0.1:{args.port}/infer', flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            ssh.terminate()
            ssh.wait(timeout=10)


if __name__ == '__main__':
    main()
