"""Build an offline HTML replay and a portable loopback viewer from a V4 recording."""
import argparse
import base64
import gzip
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tarfile
import zipfile

import numpy as np

from .unity_assets import ROOT, DEST, export, build_scene
from .web_view import HERE, NAME


def three():
    cache = ROOT / 'tmp/kitchen-web-build'
    cache.mkdir(parents=True, exist_ok=True)
    package = cache / 'three-0.160.0.tgz'
    if not package.is_file():
        subprocess.run(['npm', 'pack', 'three@0.160.0', '--ignore-scripts', '--silent',
                        '--cache', '.cache'], cwd=cache, check=True)
    if hashlib.sha256(package.read_bytes()).hexdigest() != '1ee2f935c4f555814b388e87b5ef78a44856bd2e9d0feb88643a6e193fb42856':
        raise ValueError('Unexpected Three.js archive')
    with tarfile.open(package) as tar:
        license_text = tar.extractfile('package/LICENSE').read().decode()
        code = tar.extractfile('package/build/three.min.js').read().decode()
    return '/*\n' + license_text + '\n*/\n' + code


def compressed(data):
    return base64.b64encode(gzip.compress(data, compresslevel=5, mtime=0)).decode()


def mesh(key):
    raw = (DEST / (key + '.bytes')).read_bytes()
    magic, n = struct.unpack_from('<8sI', raw)
    if magic.rstrip(b'\0') != b'KMSH1' or key != 'mesh_' + hashlib.sha256(raw).hexdigest()[:20]:
        raise ValueError(key)
    # Merge only corners with the same position AND normal, keeping hard edges.
    vertices = np.frombuffer(raw, dtype='<f4', offset=12).reshape(2, n, 3)
    packed = np.concatenate(vertices, axis=1)
    attrs, indices = np.unique(packed, axis=0, return_inverse=True)
    return compressed(struct.pack('<I', len(attrs)) + attrs.astype('<f4').tobytes() + indices.astype('<u4').tobytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recording', type=Path, help='world.jsonl from cloud.py')
    args = parser.parse_args()
    if not (DEST / 'scene.json').exists():
        export(build_scene(layout_id='kitchen_v3_norice_candidate_013', seed=0), DEST)
    scene = json.loads((DEST / 'scene.json').read_text())
    if scene['transform_id'] != 'kitchen_C_xzy_1to1_v1':
        raise ValueError('Unsupported scene axes')
    keys = {g['mesh'] for g in scene['geoms'] if g['mesh']}
    data = args.recording.read_bytes()
    if not data.strip() or any(json.loads(line)['sceneHash'] != scene['model_scene_sha256']
                               for line in data.splitlines() if line.strip()):
        raise ValueError('Recording does not match scene')
    payload = dict(scene=scene, meshes={key: mesh(key) for key in sorted(keys)}, demo=compressed(data))
    html = (HERE / 'viewer.html').read_text().replace('/*THREE_LIBRARY*/', three())
    html = html.replace('/*VIEWER_DATA*/', json.dumps(payload, separators=(',', ':')).replace('</', '<\\/'))
    target = ROOT / 'tmp' / NAME
    target.write_text(html)
    kit = target.with_name('KitchenV4-Web.zip')
    with zipfile.ZipFile(kit, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(target, NAME)
        for name in ['web_view.py', 'connect.py', 'cloud.py', 'WEB.md']:
            archive.write(HERE / name, name)
    print(target, kit)


if __name__ == '__main__':
    main()
