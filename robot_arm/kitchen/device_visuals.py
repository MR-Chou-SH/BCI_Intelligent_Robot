"""Device-state visuals added to MjvScene, never to the physics model.

Call after each renderer.update_scene: that call clears the previous frame's
decorations. Heating and cleaned states must come from DeviceState at the same tick.
"""
import math

import mujoco
import numpy as np

from .fruit_textures import BANANA_RADIUS, BANANA_SEGMENTS, FRUIT_GEOM_MATERIALS

DEVICE_VISUALS_VERSION = "kitchen_device_visuals_v3"

LAMP_HOUSING_RGBA = [.055, .06, .065, 1.]
LAMP_OFF_RGBA = [.11, .11, .10, 1.]
LAMP_AMBER_RGBA = [1., .32, .025, 1.]
LAMP_GREEN_RGBA = [.06, .95, .24, 1.]
STEM_WOOD_RGBA = [.30, .19, .10, 1.]
TOMATO_CALYX_RGBA = [.14, .46, .14, 1.]
WATER_DROP_RGBA = [.86, .96, 1., .34]
WATER_GLINT_RGBA = [.98, 1., 1., .62]

# Deterministic droplet directions (azimuth_deg, elevation_deg, radius_m) in body space.
SPHERE_DROPLETS = (
    (18., 54., .0018),
    (74., 36., .0022),
    (112., 48., .0014),
    (148., 62., .0017),
    (202., 42., .0021),
    (244., 26., .0015),
    (278., 52., .0019),
    (324., 40., .0016),
    (52., 20., .0014),
    (168., 22., .0016),
    (296., 66., .0013),
)
BANANA_DROPLETS = (
    (0, -.38, 64., .0017),
    (0, .18, 34., .0020),
    (0, .52, 114., .0014),
    (1, -.58, 76., .0021),
    (1, -.12, 46., .0016),
    (1, .22, 92., .0019),
    (1, .52, 126., .0015),
    (2, -.42, 58., .0018),
    (2, .12, 102., .0020),
    (2, .48, 42., .0015),
)


def _geom(scene, kind, size, position, color, rotation=None, emission=0.,
          specular=.6, shininess=.8):
    if scene.ngeom >= scene.maxgeom:
        raise RuntimeError("No render geometry capacity for kitchen device visuals")
    geom = scene.geoms[scene.ngeom]
    mujoco.mjv_initGeom(geom, kind, np.asarray(size, dtype=float),
                        np.asarray(position, dtype=float),
                        np.eye(3).ravel() if rotation is None else np.asarray(rotation).ravel(),
                        np.asarray(color, dtype=np.float32))
    geom.category = mujoco.mjtCatBit.mjCAT_DECOR
    geom.objtype = mujoco.mjtObj.mjOBJ_UNKNOWN
    geom.objid = -1
    geom.emission = emission
    geom.specular = specular
    geom.shininess = shininess
    scene.ngeom += 1
    return geom


def _normal_frame(world_normal: np.ndarray) -> np.ndarray:
    z = np.asarray(world_normal, dtype=float)
    norm = float(np.linalg.norm(z))
    z = np.array([0., 0., 1.]) if norm < 1e-9 else z / norm
    ref = np.array([1., 0., 0.]) if abs(z[0]) < .85 else np.array([0., 1., 0.])
    x = np.cross(ref, z)
    x /= np.linalg.norm(x)
    y = np.cross(z, x)
    return np.column_stack((x, y, z))


def _add_droplet(scene, surface_pos: np.ndarray, world_normal: np.ndarray, radius: float):
    rot = _normal_frame(world_normal)
    center = surface_pos + rot[:, 2] * (radius * .26)
    _geom(scene, mujoco.mjtGeom.mjGEOM_ELLIPSOID, [radius, radius * .86, radius * .46],
          center, WATER_DROP_RGBA, rot, emission=.08, specular=.98, shininess=.98)
    _geom(scene, mujoco.mjtGeom.mjGEOM_SPHERE, [radius * .24, 0., 0.],
          center + rot[:, 2] * (radius * .28) + rot[:, 0] * (radius * .18), WATER_GLINT_RGBA,
          emission=.35, specular=1., shininess=1.)


def _add_fruit_stems(scene, model, data, cleaned):
    """Draw natural 3D woody stems / tomato calyx rigidly attached to each fruit body."""
    stem_rgba = [.34, .22, .11, 1.]
    for name, z0, z1, tilt_x, rad in (
        ("apple", .0305, .0435, .0035, .0017),
        ("pear", .0335, .0475, -.0030, .0018),
    ):
        bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, name)
        if bid < 0:
            continue
        bpos = data.xpos[bid]
        brot = data.xmat[bid].reshape(3, 3)
        p0 = bpos + brot @ np.array([0., 0., z0])
        p1 = bpos + brot @ np.array([tilt_x, .0015, z1])
        stem = _geom(scene, mujoco.mjtGeom.mjGEOM_CAPSULE, [rad, 1., 0.], p0,
                     stem_rgba if name in cleaned else STEM_WOOD_RGBA,
                     specular=.35 if name in cleaned else .08, shininess=.3)
        mujoco.mjv_connector(stem, mujoco.mjtGeom.mjGEOM_CAPSULE, rad, p0, p1)

    t_bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "tomato")
    if t_bid >= 0:
        bpos = data.xpos[t_bid]
        brot = data.xmat[t_bid].reshape(3, 3)
        calyx_rgba = [.12, .54, .14, 1.] if "tomato" in cleaned else [.22, .38, .20, 1.]
        spec = .65 if "tomato" in cleaned else .08
        for k in range(5):
            ang = 2. * math.pi * k / 5. + .2
            ca, sa = math.cos(ang), math.sin(ang)
            lrot = np.array([[ca, -sa, 0.], [sa, ca, 0.], [0., 0., 1.]])
            spos = bpos + brot @ np.array([.0065 * ca, .0065 * sa, .0312])
            _geom(scene, mujoco.mjtGeom.mjGEOM_ELLIPSOID, [.0075, .0024, .0011],
                  spos, calyx_rgba, brot @ lrot, specular=spec, shininess=.5)
        p0 = bpos + brot @ np.array([0., 0., .0310])
        p1 = bpos + brot @ np.array([.0018, -.0012, .0400])
        ped = _geom(scene, mujoco.mjtGeom.mjGEOM_CAPSULE, [.0016, 1., 0.], p0,
                    calyx_rgba, specular=spec, shininess=.5)
        mujoco.mjv_connector(ped, mujoco.mjtGeom.mjGEOM_CAPSULE, .0016, p0, p1)


PEAR_HULL_Z = np.array([-.045, -.035, -.018, .005, .028, .045])
PEAR_HULL_R = np.array([.012, .025, .032, .027, .015, .003])


def _pear_surface_point(az_rad: float, el_rad: float) -> tuple[np.ndarray, np.ndarray]:
    z = float(np.clip(.034 * math.sin(el_rad) - .006, -.034, .034))
    r = float(np.interp(z, PEAR_HULL_Z, PEAR_HULL_R))
    dr_dz = float(np.interp(z + .001, PEAR_HULL_Z, PEAR_HULL_R) - np.interp(z - .001, PEAR_HULL_Z, PEAR_HULL_R)) / .002
    ca, sa = math.cos(az_rad), math.sin(az_rad)
    pt = np.array([r * ca, r * sa, z])
    nrm = np.array([ca, sa, -dr_dz])
    nrm /= np.linalg.norm(nrm)
    return pt, nrm


def _apply_clean_fruit_visuals(scene, model, data, cleaned):
    """Swap cleaned fruit geoms from dusty unwashed to vibrant glossy washed textures + water droplets."""
    target_geoms = {}
    for gname, (_, washed_mat_name) in FRUIT_GEOM_MATERIALS.items():
        fruit = gname.split("_")[0]
        if fruit not in cleaned:
            continue
        gid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, gname)
        mid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, washed_mat_name)
        if gid >= 0 and mid >= 0:
            tid = int(model.mat_texid[mid, mujoco.mjtTextureRole.mjTEXROLE_RGB])
            target_geoms[gid] = (mid, tid)

    if target_geoms:
        mj_geom_type = int(mujoco.mjtObj.mjOBJ_GEOM)
        for idx in range(scene.ngeom):
            sg = scene.geoms[idx]
            if int(sg.objtype) == mj_geom_type and int(sg.objid) in target_geoms:
                mid, tid = target_geoms[int(sg.objid)]
                sg.matid = mid
                if hasattr(sg, "texid"):
                    sg.texid = tid
                sg.rgba[:] = [1., 1., 1., 1.]
                sg.specular = float(model.mat_specular[mid])
                sg.shininess = float(model.mat_shininess[mid])
                sg.emission = .06

    # Add glistening 3D water droplets on the cleaned fruit's skin.
    for name in sorted(cleaned):
        bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, name)
        if bid < 0:
            continue
        bpos = data.xpos[bid]
        brot = data.xmat[bid].reshape(3, 3)
        if name == "banana":
            for seg_idx, frac, ang_deg, drop_r in BANANA_DROPLETS:
                a, b = (np.asarray(p, dtype=float) for p in BANANA_SEGMENTS[seg_idx])
                axis = b - a
                axis_dir = axis / np.linalg.norm(axis)
                up_ref = np.array([0., 0., 1.])
                ortho1 = up_ref - np.dot(up_ref, axis_dir) * axis_dir
                ortho1 /= np.linalg.norm(ortho1)
                ortho2 = np.cross(axis_dir, ortho1)
                ang = math.radians(ang_deg)
                local_n = math.sin(ang) * ortho1 + math.cos(ang) * ortho2
                center_pt = .5 * (a + b) + .5 * frac * axis
                surf_local = center_pt + BANANA_RADIUS * local_n
                _add_droplet(scene, bpos + brot @ surf_local, brot @ local_n, drop_r)
        elif name == "pear":
            for az_deg, el_deg, drop_r in SPHERE_DROPLETS:
                pt_local, n_local = _pear_surface_point(math.radians(az_deg), math.radians(el_deg))
                _add_droplet(scene, bpos + brot @ pt_local, brot @ n_local, drop_r)
        else:
            gid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, f"{name}_collision")
            if gid < 0:
                continue
            rad = float(model.geom_size[gid, 0])
            for az_deg, el_deg, drop_r in SPHERE_DROPLETS:
                az, el = math.radians(az_deg), math.radians(el_deg)
                n_local = np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)])
                _add_droplet(scene, bpos + brot @ (rad * n_local), brot @ n_local, drop_r)


def add_device_visuals(scene, model, data, device_state=None):
    """Draw faucet flow, wash-complete lamp, realistic fruit textures/droplets, and 3-state microwave lamp.

    Water uses the identical 40-degree joint threshold as DeviceState.
    - Wash lamp (on faucet deck, visible to global and left-wrist cameras):
      dark when idle, amber while washing (<2s), steady bright green once cleaned (>=2s).
    - Fruits carry realistic procedural cubemap textures: dusty/soiled matte before washing,
      swapping at >=2s to vibrant glossy peel textures with glistening 3D water droplets.
    - Microwave lamp (front panel + upper-front top bezel):
      dark when idle, amber during the 2s heating cycle, steady bright green once heated.
    """
    cleaned = set(device_state.get("cleaned") or ()) if device_state is not None else set()
    _add_fruit_stems(scene, model, data, cleaned)
    if cleaned:
        _apply_clean_fruit_visuals(scene, model, data, cleaned)

    switch = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, "faucet_switch")
    spout = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "faucet_spout")
    floor = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "sink_floor")
    faucet = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "faucet")
    water_on = min(switch, spout, floor) >= 0 and data.qpos[model.jnt_qposadr[switch]] >= math.radians(40)
    if water_on:
        axis = data.geom_xmat[spout].reshape(3, 3)[:, 2]
        ends = data.geom_xpos[spout] + np.array([-1., 1.])[:, None] * model.geom_size[spout, 1] * axis
        base = data.xpos[model.geom_bodyid[spout]]
        # A capsule's local Z is along the spout; choose its free end, not stem.
        start = ends[np.argmax(np.linalg.norm(ends[:, :2] - base[:2], axis=1))].copy()
        start[2] -= model.geom_size[spout, 0] * .65
        end = start.copy()
        end[2] = data.geom_xpos[floor, 2] + model.geom_size[floor, 2] + .004
        if start[2] > end[2]:
            outer_rgba = [.28, .88, .96, .44] if cleaned else [.40, .76, .96, .38]
            inner_rgba = [.84, .98, 1., .84] if cleaned else [.78, .94, 1., .72]
            for radius, color in ((.008, outer_rgba), (.0035, inner_rgba)):
                geom = _geom(scene, mujoco.mjtGeom.mjGEOM_CYLINDER, [radius, 1., 0.],
                             start, color, emission=.25 if cleaned else .15)
                mujoco.mjv_connector(geom, mujoco.mjtGeom.mjGEOM_CYLINDER, radius, start, end)

    if faucet >= 0:
        f_pos = data.xpos[faucet]
        f_rot = data.xmat[faucet].reshape(3, 3)
        post_base = f_pos + f_rot @ np.array([.105, .038, .015])
        lamp_box = f_pos + f_rot @ np.array([.105, .038, .130])
        post = _geom(scene, mujoco.mjtGeom.mjGEOM_CAPSULE, [.005, 1., 0.], post_base, LAMP_HOUSING_RGBA)
        mujoco.mjv_connector(post, mujoco.mjtGeom.mjGEOM_CAPSULE, .005, post_base, lamp_box)
        _geom(scene, mujoco.mjtGeom.mjGEOM_BOX, [.020, .014, .020], lamp_box, LAMP_HOUSING_RGBA, f_rot)
        wash_color = LAMP_GREEN_RGBA if cleaned else (LAMP_AMBER_RGBA if water_on else LAMP_OFF_RGBA)
        wash_emit = 1. if (cleaned or water_on) else 0.
        _geom(scene, mujoco.mjtGeom.mjGEOM_SPHERE, [.018, 0., 0.],
              lamp_box + f_rot @ np.array([0., -.008, .004]), wash_color, emission=wash_emit)

    micro = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "microwave")
    button = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "microwave_button")
    if min(micro, button) >= 0:
        rotation = data.xmat[micro].reshape(3, 3)
        heating = device_state is not None and device_state.get("heating") is not None
        heated = device_state is not None and bool(device_state.get("heated"))
        lamp_color = LAMP_AMBER_RGBA if heating else (LAMP_GREEN_RGBA if heated else [.12, .075, .035, 1.])
        lamp_emit = 1. if (heating or heated) else 0.
        # 1) Upper front panel lamp, visible to right_wrist and front/oblique views.
        local = np.array([model.body_pos[button, 0] - .014,
                          model.body_pos[button, 1] * .25, .30])
        position = data.xpos[micro] + rotation @ local
        _geom(scene, mujoco.mjtGeom.mjGEOM_BOX, [.006, .023, .023],
              position, LAMP_HOUSING_RGBA, rotation)
        _geom(scene, mujoco.mjtGeom.mjGEOM_SPHERE, [.017, 0., 0.],
              position + rotation @ [-.008, 0., 0.], lamp_color, emission=lamp_emit)
        # 2) Upper-front roof bezel beacon, unobstructed from overhead global VLA cameras.
        top_box = data.xpos[micro] + rotation @ np.array([-.185, 0., .346])
        _geom(scene, mujoco.mjtGeom.mjGEOM_BOX, [.016, .042, .007],
              top_box, LAMP_HOUSING_RGBA, rotation)
        _geom(scene, mujoco.mjtGeom.mjGEOM_BOX, [.012, .034, .006],
              top_box + rotation @ [-.003, 0., .005], lamp_color, rotation, emission=lamp_emit)
