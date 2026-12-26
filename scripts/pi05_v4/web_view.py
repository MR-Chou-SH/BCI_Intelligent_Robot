"""Serve the self-contained browser viewer and bridge the read-only loopback world feed."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket

HERE = Path(__file__).resolve().parent
NAME = 'KitchenV4.html'
DEFAULT = HERE / NAME if (HERE / NAME).exists() else HERE.parent.parent / 'tmp' / NAME


class Viewer(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get('Host') not in self.server.hosts:
            self.send_error(403)
            return
        if self.path in ('/', '/' + NAME):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(self.server.page)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Frame-Options', 'DENY')
            self.end_headers()
            self.wfile.write(self.server.page)
            return
        if self.path != '/events':
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b'retry: 750\n\n')
        # No inbound controls or credentials. The browser reconnects when an
        # episode finishes, so the page may also be opened before cloud.py.
        try:
            with socket.create_connection(('127.0.0.1', self.server.source), timeout=2) as sock:
                sock.settimeout(10)
                with sock.makefile('rb') as stream:
                    while True:
                        line = stream.readline(262144)
                        if not line.endswith(b'\n') or b'\r' in line:
                            break
                        self.wfile.write(b'data: ' + line + b'\n')
        except OSError:
            pass

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--source', type=int, default=11032)
    parser.add_argument('--page', type=Path, default=DEFAULT)
    args = parser.parse_args()
    if not args.page.is_file():
        parser.error('Missing KitchenV4.html. Unpack the web kit or run scripts.pi05_v4.build_web first.')
    if args.port == args.source:
        parser.error('Choose separate HTTP and TCP ports')
    with ThreadingHTTPServer(('127.0.0.1', args.port), Viewer) as server:
        server.source = args.source
        server.page = args.page.read_bytes()
        server.hosts = {f'{name}:{server.server_port}' for name in ('localhost', '127.0.0.1')}
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
