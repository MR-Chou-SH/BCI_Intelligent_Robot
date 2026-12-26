"""Offline checks for cloud snapshots and the Unity mirror format."""
import base64
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zlib
from unittest.mock import Mock

import numpy as np

from integration.kitchen.vla.cloud_rollout import encode, pose_packet
from scripts.pi05_v4 import cloud, unity_assets


class CloudTests(unittest.TestCase):
    def test_float32_stream_after_dropped_snapshot(self):
        codec, decoder = zlib.compressobj(1), zlib.decompressobj()
        world = dict(bodies=[dict(id=0, name='arm', position=[0., 0., .9], quaternion_wxyz=[1., 0., 0., 0.])],
                     state16=list(range(16)), sceneHash='x')
        previous = world
        for sequence in (1, 2, 4, 7):
            packet = pose_packet(dict(world, sequence=sequence, simTick=sequence*20), codec)
            previous = cloud.decode_pose(base64.b64decode(packet), previous, decoder)
            self.assertEqual(previous['sequence'], sequence)
            self.assertEqual(previous['sceneHash'], 'x')
            self.assertEqual(previous['state16'], list(range(16)))
            self.assertAlmostEqual(previous['bodies'][0]['position'][2], .9)

    def test_relay_and_replay(self):
        relay = Mock()
        state = dict(type='world', schema=1, sceneHash='scene', sequence=8, simTick=20, runtimeSession='a')
        second = dict(state, sequence=9, simTick=40)
        frames = ''.join('WORLD ' + encode(s) + '\n' for s in (state, second))
        result = 'REPORT ' + encode(dict(status='POLICY_SUCCESS', clean_success=True)) + '\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run'
            report = cloud.receive(io.BytesIO((frames + result).encode()), path, relay)
            self.assertEqual(report['local_stream']['frames'], 2)
            self.assertEqual(json.loads(relay.publish.call_args.args[0]), second)
            cloud.replay(path / 'world.jsonl', relay)
            self.assertNotEqual(json.loads(relay.publish.call_args.args[0])['runtimeSession'], 'a')
            with self.assertRaises(ValueError):
                cloud.receive(io.BytesIO((frames * 2).encode()), path.parent/'invalid', relay)
            with self.assertRaises(ConnectionError):
                cloud.receive(io.BytesIO(frames.encode()), path.parent/'incomplete', relay)

    def test_axis_conversion_and_mesh_winding(self):
        q = [0.5, 0.5, -0.5, 0.5]
        self.assertEqual(unity_assets.pose(np.array([1, 2, 3]), np.array(q)),
                         dict(position=[1, 3, 2], quaternion_wxyz=[.5, -.5, -.5, .5]))
        model = Mock(mesh_faceadr=[0], mesh_facenum=[1], mesh_vertadr=[0], mesh_normaladr=[0],
                     mesh_face=np.array([[0, 1, 2]]), mesh_facenormal=np.array([[0, 0, 0]]),
                     mesh_vert=np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]]), mesh_normal=np.array([[0, 0, 1]]))
        blob = unity_assets.mesh_bytes(model, 0)
        self.assertEqual(struct.unpack('<8sI', blob[:12]), (b'KMSH1\0\0\0', 3))
        verts = np.frombuffer(blob[12:], dtype='<f4').reshape(-1, 3)
        np.testing.assert_equal(np.cross(verts[1], verts[2]), verts[3])
