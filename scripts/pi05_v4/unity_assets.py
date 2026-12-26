"""Export the exact V4 layout for KitchenSceneMirror, using a matching MuJoCo environment."""
import hashlib
import json
from pathlib import Path
import struct
import zipfile


from robot_arm.kitchen.layouts import layout_code_sha256
from robot_arm.kitchen.model import build_scene

ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / 'm7_unity6000'
DEST = PROJECT / 'Assets/Resources/KitchenCloudV4'
FRUIT = {'apple': [.80, .055, .025], 'pear': [.67, .8, .18],
         'banana': [1, .79, .09], 'tomato': [.94, .17, .065]}


def pose(position, quaternion):
    w, x, y, z = quaternion.tolist()
    return dict(position=position[[0, 2, 1]].tolist(), quaternion_wxyz=[w, -x, -z, -y])


def mesh_bytes(model, index):
    start = model.mesh_faceadr[index]
    faces = slice(start, start + model.mesh_facenum[index])

    def corners(array, indices, offset):
        # Swap Y/Z and reverse triangle winding to preserve the outer face.
        order = indices[faces][:, [0, 2, 1]].reshape(-1)
        return array[order + offset[index]][:, [0, 2, 1]].astype('<f4').tobytes()

    vertices = corners(model.mesh_vert, model.mesh_face, model.mesh_vertadr)
    normals = corners(model.mesh_normal, model.mesh_facenormal, model.mesh_normaladr)
    return struct.pack('<8sI', b'KMSH1', len(vertices)//12) + vertices + normals


def export(scene, dest):
    dest.mkdir(parents=True, exist_ok=True)
    model, data = scene.model, scene.data
    bodies = [dict(id=i, name=model.body(i).name, **pose(data.xpos[i], data.xquat[i]))
              for i in range(model.nbody)]
    geoms = []
    for i in range(model.ngeom):
        if model.geom_group[i] == 3:
            continue
        mat = model.geom_matid[i]
        rgba = model.geom_rgba[i].tolist()
        if mat >= 0:
            rgba = model.mat_rgba[mat].tolist()
            # The basic mirror uses flat colors in place of procedural textures.
            name = model.mat(mat).name
            if name.startswith('fruit_'):
                rgba[:3] = FRUIT[name.split('_')[1]]
        if rgba[3] <= 0:
            continue
        key = ''
        if model.geom_type[i] == 7:
            blob = mesh_bytes(model, model.geom_dataid[i])
            key = 'mesh_' + hashlib.sha256(blob).hexdigest()[:20]
            (dest / (key + '.bytes')).write_bytes(blob)
        geoms.append(dict(id=i, name=model.geom(i).name or f'geom_{i}', body_id=int(model.geom_bodyid[i]),
                          type=int(model.geom_type[i]), mesh=key, native_size=model.geom_size[i].tolist(),
                          rgba=rgba, **pose(model.geom_pos[i], model.geom_quat[i])))
    manifest = dict(schema=1, transform_id='kitchen_C_xzy_1to1_v1', layout_id=scene.layout_id,
                    model_scene_sha256=scene.scene_sha256, model_source_sha256=scene.source_sha256,
                    model_builder_sha256=scene.builder_sha256, model_compiled_sha256=scene.compiled_model_sha256,
                    layout_code_sha256=layout_code_sha256(), layout_manifest_sha256=scene.layout_sha256,
                    seed=scene.seed, bodies=bodies, geoms=geoms)
    (dest / 'scene.json').write_text(json.dumps(manifest, allow_nan=False))
    return manifest


def package(manifest, target):
    scripts = ['BCI/Kitchen/KitchenPlatformView', 'BCI/Kitchen/KitchenSceneMirror', 'Editor/KitchenCloudView']
    paths = {PROJECT / 'Assets' / (s + ext) for s in scripts for ext in ['.cs', '.cs.meta']}
    paths.add(DEST / 'scene.json')
    paths.update(DEST / (g['mesh'] + '.bytes') for g in manifest['geoms'] if g['mesh'])
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(paths):
            archive.write(path, path.relative_to(PROJECT))
    print(manifest['model_scene_sha256'], len(manifest['bodies']), len(manifest['geoms']), target)


if __name__ == '__main__':
    scene = build_scene(layout_id='kitchen_v3_norice_candidate_013', seed=0)
    package(export(scene, DEST), ROOT / 'tmp/KitchenCloudV4-Unity.zip')
